"""
QR menu and ordering.

The customer-facing side is UNAUTHENTICATED, so everything here assumes hostile input:
  * a table is identified only by an unguessable token (rotating it kills every printed copy);
  * the customer never supplies a price - the real price is read from the item when the order is
    created, and quantities / line counts / text lengths are bounded server-side;
  * only items someone has explicitly published (menu_visible) can be ordered, and never costs,
    stock levels or other orders are exposed;
  * every public action is rate limited, and a table can only hold a few waiting orders at once.

A QR order is a REQUEST (QrOrder). It becomes a real POS Order when staff accept it (or at once,
if the restaurant turned approval off), through the same add_line()/kitchen firing the till uses.
"""
from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime

from flask import current_app

from app.core.authz import allowed_branch_ids
from app.core.errors import BusinessRuleError, NotFoundError, TooManyRequestsError, ValidationError
from app.core.money import D, money
from app.core.ratelimit import RateLimiter
from app.extensions import db
from app.models.inventory import InventoryCategory, InventoryItem, Location
from app.models.kitchen import KitchenTicketLine
from app.models.pos import Order, ProductModifier, Table
from app.models.qr import QrOrder, QrOrderLine, TableCall
from app.services import audit
from app.services import settings as settings_svc

# Exactly what new_token() can produce. Anything else is rejected BEFORE it reaches the database
# (a NUL byte in a lookup value would otherwise make PostgreSQL raise an error on a public page).
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")

GUEST = "qr-guest"  # the audit username for things done from a customer's phone
MAX_FORM_FIELDS = 400  # never scan more than this many submitted fields
KITCHEN_LABELS = {"queued": "Sent to the kitchen", "preparing": "Being prepared", "ready": "Ready",
                  "served": "Served", "cancelled": "Cancelled"}


def enabled() -> bool:
    return bool(settings_svc.get("qr.enabled"))


def new_token() -> str:
    return secrets.token_urlsafe(24)  # 192 bits of randomness


# ============================================================================ rate limits ==========

def _limiter(name: str, limit: int, window: int) -> RateLimiter:
    pool = current_app.extensions.setdefault("qr_limiters", {})
    if name not in pool:
        pool[name] = RateLimiter(limit, window)
    return pool[name]


def check_order_limits(table: Table, ip: str | None) -> None:
    if not (_limiter("order_table", 10, 600).allow(f"t{table.id}")
            and _limiter("order_ip", 30, 3600).allow(f"ip{ip}")):
        raise TooManyRequestsError("Too many orders from this table just now. Please ask a member of staff.")


def check_call_limits(table: Table, ip: str | None) -> None:
    if not (_limiter("call_table", 6, 600).allow(f"t{table.id}") and _limiter("call_ip", 30, 3600).allow(f"ip{ip}")):
        raise TooManyRequestsError("Please wait a moment before calling again.")


def note_failed_lookup(ip: str | None) -> None:
    """Called on every unknown/disabled token, so guessing codes gets an address blocked quickly."""
    if not _limiter("probe", 30, 600).allow(f"ip{ip}"):
        raise TooManyRequestsError("Too many attempts. Try again later.")


# ============================================================================ table tokens =========

def ensure_token(table: Table) -> str:
    if not table.qr_token:
        table.qr_token = new_token()
        db.session.flush()
    return table.qr_token


def regenerate_token(actor, table: Table) -> str:
    table.qr_token = new_token()
    db.session.flush()
    audit.log("qr.token_regenerate", "qr", record_type="table", record_id=table.id, branch_id=table.branch_id,
              reference=table.name)
    return table.qr_token


def table_for_token(token: str | None) -> Table | None:
    """The table a QR belongs to, or None. None for every failure (disabled, unknown, inactive table
    or branch) so a visitor cannot tell the cases apart."""
    if not enabled() or not token or not _TOKEN_RE.match(token):
        return None
    t = db.session.scalar(db.select(Table).where(Table.qr_token == token))
    if t is None or not t.is_active or not t.branch.is_active:
        return None
    return t


def base_url(request_host_url: str) -> str:
    return (settings_svc.get("qr.base_url") or request_host_url).strip().rstrip("/")


def table_url(table: Table, request_host_url: str) -> str:
    return f"{base_url(request_host_url)}/m/{ensure_token(table)}"


def is_local_address(url: str) -> bool:
    return any(h in url for h in ("://localhost", "://127.", "://0.0.0.0", "://[::1]"))


# ============================================================================ the menu =============

def menu_for(table: Table) -> list[dict]:
    """Published items grouped by category - only what a customer may see (name, text, price)."""
    rows = db.session.execute(
        db.select(InventoryItem, db.func.coalesce(InventoryCategory.name, "Menu"))
        .outerjoin(InventoryCategory, InventoryCategory.id == InventoryItem.category_id)
        .where(InventoryItem.menu_visible.is_(True), InventoryItem.is_active.is_(True),
               InventoryItem.selling_price.isnot(None))
        .order_by(db.func.coalesce(InventoryCategory.name, "Menu"), InventoryItem.name)).all()
    ids = [i.id for i, _ in rows]
    mods: dict[int, list] = {}
    if ids:
        for m in db.session.scalars(db.select(ProductModifier).where(
                ProductModifier.item_id.in_(ids), ProductModifier.is_active.is_(True)).order_by(ProductModifier.name)):
            mods.setdefault(m.item_id, []).append({"id": m.id, "name": m.name, "price_delta": money(m.price_delta)})
    groups: dict[str, list] = {}
    for item, cat in rows:
        groups.setdefault(cat, []).append({
            "id": item.id, "name": item.name, "description": item.menu_description or "",
            "price": money(item.selling_price), "sold_out": bool(item.menu_sold_out),
            "modifiers": mods.get(item.id, [])})
    return [{"category": c, "items": items} for c, items in groups.items()]


def open_order_for(table: Table) -> Order | None:
    return db.session.scalar(db.select(Order).where(Order.table_id == table.id, Order.status == "open"))


# ============================================================================ placing an order =====

def submit_order(table: Table, form, ip: str | None) -> QrOrder:
    """Validate what a customer sent and store it as a pending request (or accept it at once)."""
    if len(form) > MAX_FORM_FIELDS:
        raise ValidationError("That order is too large.")
    max_qty = int(settings_svc.get("qr.max_quantity"))
    max_lines = int(settings_svc.get("qr.max_lines"))
    errors, wanted = {}, {}
    for key in form.keys():
        if key.startswith("qty_") and key[4:].isdigit():
            raw = (form.get(key) or "").strip()
            if raw in ("", "0"):
                continue
            if not raw.isdigit() or not 1 <= int(raw) <= max_qty:
                errors[key] = f"Choose a quantity from 1 to {max_qty}."
                continue
            wanted[int(key[4:])] = int(raw)
    if errors:
        raise ValidationError("Please check the quantities.", details=errors)
    if not wanted:
        raise ValidationError("Choose at least one item.", details={"items": "Choose at least one item."})
    if len(wanted) > max_lines:
        raise ValidationError(f"Please order at most {max_lines} different items at a time.")

    items = {i.id: i for i in db.session.scalars(db.select(InventoryItem).where(InventoryItem.id.in_(list(wanted))))}
    lines = []
    for item_id, qty in wanted.items():
        item = items.get(item_id)
        if item is None or not (item.menu_visible and item.is_active and item.selling_price is not None):
            raise ValidationError("An item on your order is no longer on the menu. Please reload the page.")
        if item.menu_sold_out:
            raise ValidationError(f"Sorry, {item.name} is sold out.")
        mods = []
        for raw in dict.fromkeys(form.getlist(f"mod_{item_id}")):  # de-duplicated, order kept
            m = db.session.get(ProductModifier, int(raw)) if raw.isdigit() else None
            if m is None or m.item_id != item.id or not m.is_active:
                raise ValidationError("An option on your order is no longer available. Please reload the page.")
            mods.append({"id": m.id, "name": m.name, "price_delta": str(money(m.price_delta))})
        lines.append(QrOrderLine(item_id=item.id, item_name=item.name, quantity=qty,
                                 unit_price=money(item.selling_price), modifiers=mods or None))

    if table.status != "available" and open_order_for(table) is None:
        raise BusinessRuleError("This table isn't open for ordering right now. Please ask a member of staff.")
    waiting = db.session.scalar(db.select(db.func.count(QrOrder.id)).where(
        QrOrder.table_id == table.id, QrOrder.status == "pending"))
    if waiting >= int(settings_svc.get("qr.max_pending_per_table")):
        raise BusinessRuleError("You already have orders waiting for approval. Please wait for them to be accepted.")

    qr = QrOrder(public_id=new_token(), table_id=table.id, branch_id=table.branch_id, status="pending",
                 customer_note=(form.get("note") or "").strip()[:255] or None, ip=ip, lines=lines)
    db.session.add(qr)
    db.session.flush()
    audit.log("qr.order.submit", "qr", record_type="qr_order", record_id=qr.id, branch_id=qr.branch_id,
              reference=table.name, username=GUEST, after={"lines": len(lines)})
    if not settings_svc.get("qr.require_approval"):
        accept(None, qr)
    return qr


# ============================================================================ staff decisions ======

def _location_for(branch_id: int) -> Location:
    """Where a QR order is served from: the branch's kitchen if it has one, else its first active location."""
    locs = list(db.session.scalars(db.select(Location).where(
        Location.branch_id == branch_id, Location.is_active.is_(True)).order_by(Location.id)))
    kitchens = [loc for loc in locs if loc.location_type == "kitchen"]
    if not (kitchens or locs):
        raise BusinessRuleError("This branch has no active location to serve from.")
    return (kitchens or locs)[0]


def _locked(qr_id: int) -> QrOrder:
    """Re-read a QR order under a row lock, REFRESHING it from the database.

    populate_existing matters: the view has usually loaded this order already, and by default
    SQLAlchemy keeps those old attribute values even when the locked read returns newer ones. Without
    it, two staff pressing Accept at the same instant would both see "pending" and both add the items.
    """
    return db.session.execute(
        db.select(QrOrder).where(QrOrder.id == qr_id).with_for_update(of=QrOrder)
        .execution_options(populate_existing=True)).scalar_one()


def accept(actor, qr: QrOrder) -> Order:
    """Turn the request into real order lines on the table's order (all-or-nothing)."""
    from app.services import kitchen as kitchen_svc
    from app.services import pos as pos_svc

    locked = _locked(qr.id)
    if locked.status != "pending":
        raise BusinessRuleError("This order has already been handled.")
    table = locked.table
    if not table.is_active:
        raise BusinessRuleError("This table is no longer active.")

    order = open_order_for(table)
    if order is None:
        loc = _location_for(table.branch_id)
        order = Order(order_number=pos_svc._next_number("pos.order_number_prefix", Order), branch_id=table.branch_id,
                      location_id=loc.id, order_type="dine_in", table_id=table.id, status="open", source="qr",
                      server_id=actor.id if actor else None, created_by=actor.id if actor else None)
        db.session.add(order)
        db.session.flush()
        table.status = "occupied"
        audit.log("order.start", "pos", record_type="order", record_id=order.id, branch_id=order.branch_id,
                  reference=order.order_number, after={"order_type": "dine_in", "table": table.name, "source": "qr"})

    new_lines = []
    for n, ql in enumerate(locked.lines):
        note = f"QR: {locked.customer_note}" if (n == 0 and locked.customer_note) else None
        line = pos_svc.add_line(actor, order, {"item_id": ql.item_id, "quantity": ql.quantity, "notes": note,
                                               "modifier_ids": [m["id"] for m in (ql.modifiers or [])]})
        ql.order_line_id = line.id
        new_lines.append(line)

    locked.status, locked.order_id = "accepted", order.id
    locked.decided_by, locked.decided_at = (actor.id if actor else None), datetime.now(UTC)
    if settings_svc.get("qr.auto_fire"):
        kitchen_svc.fire_lines(actor, order, new_lines)
    audit.log("qr.order.accept", "qr", record_type="qr_order", record_id=locked.id, branch_id=locked.branch_id,
              reference=order.order_number, username=None if actor else GUEST,
              after={"order": order.order_number, "automatic": actor is None})
    return order


def reject(actor, qr: QrOrder, reason: str | None) -> None:
    locked = _locked(qr.id)
    if locked.status != "pending":
        raise BusinessRuleError("This order has already been handled.")
    locked.status, locked.reject_reason = "rejected", (reason or "").strip()[:255] or None
    locked.decided_by, locked.decided_at = actor.id if actor else None, datetime.now(UTC)
    audit.log("qr.order.reject", "qr", record_type="qr_order", record_id=locked.id, branch_id=locked.branch_id,
              after={"reason": locked.reject_reason})


def cancel_by_customer(qr: QrOrder) -> None:
    locked = _locked(qr.id)
    if locked.status != "pending":
        raise BusinessRuleError("This order has already been handled by staff and can no longer be cancelled here.")
    locked.status, locked.decided_at = "cancelled", datetime.now(UTC)
    audit.log("qr.order.cancel", "qr", record_type="qr_order", record_id=locked.id, branch_id=locked.branch_id,
              username=GUEST)


# ============================================================================ lookups ==============

def order_for_customer(table: Table, public_id: str) -> QrOrder | None:
    """A customer can only ever see their own request, and only through THEIR table's code."""
    if not public_id or not _TOKEN_RE.match(public_id):
        return None
    return db.session.scalar(db.select(QrOrder).where(QrOrder.public_id == public_id, QrOrder.table_id == table.id))


def status_view(qr: QrOrder) -> dict:
    states = {}
    ids = [ql.order_line_id for ql in qr.lines if ql.order_line_id]
    if ids:
        for kl in db.session.scalars(db.select(KitchenTicketLine).where(KitchenTicketLine.order_line_id.in_(ids))):
            states[kl.order_line_id] = KITCHEN_LABELS.get(kl.ticket.status, kl.ticket.status)
    return {"status": qr.status, "reject_reason": qr.reject_reason, "note": qr.customer_note,
            "lines": [{"name": ql.item_name, "quantity": int(ql.quantity),
                       "mods": [m["name"] for m in (ql.modifiers or [])],
                       "state": states.get(ql.order_line_id, "Accepted" if qr.status == "accepted" else "")}
                      for ql in qr.lines]}


def snapshot_total(qr: QrOrder):
    """What the customer was shown the order would cost (the prices stored when they placed it)."""
    total = D(0)
    for ql in qr.lines:
        each = D(ql.unit_price) + sum((D(m["price_delta"]) for m in (ql.modifiers or [])), D(0))
        total += each * D(ql.quantity)
    return money(total)


def current_total(qr: QrOrder):
    total = D(0)
    for ql in qr.lines:
        price = D(ql.item.selling_price) if ql.item.selling_price is not None else D(0)
        for m in ql.modifiers or []:
            mod = db.session.get(ProductModifier, m["id"])
            price += D(mod.price_delta) if mod and mod.is_active else D(0)
        total += price * D(ql.quantity)
    return money(total)


# ============================================================================ staff views ==========

def _scoped(stmt, actor, column):
    ids = allowed_branch_ids(actor)
    return stmt if ids is None else stmt.where(column.in_(ids))


def pending_orders(actor) -> list[QrOrder]:
    return list(db.session.scalars(_scoped(db.select(QrOrder).where(QrOrder.status == "pending")
                                           .order_by(QrOrder.id), actor, QrOrder.branch_id)))


def recent_decided(actor, limit=15) -> list[QrOrder]:
    return list(db.session.scalars(_scoped(db.select(QrOrder).where(QrOrder.status != "pending")
                                           .order_by(QrOrder.id.desc()).limit(limit), actor, QrOrder.branch_id)))


def get_or_404(actor, qr_id: int) -> QrOrder:
    ids = allowed_branch_ids(actor)
    qr = db.session.get(QrOrder, qr_id)
    if qr is None or (ids is not None and qr.branch_id not in ids):
        raise NotFoundError("QR order not found.")
    return qr


# ============================================================================ table calls ==========

def create_call(table: Table, kind: str, ip: str | None) -> TableCall:
    if kind not in ("waiter", "bill"):
        raise ValidationError("Choose what you need.")
    existing = db.session.scalar(db.select(TableCall).where(
        TableCall.table_id == table.id, TableCall.kind == kind, TableCall.status == "open"))
    if existing:
        return existing  # already asked; don't create a pile of duplicates
    call = TableCall(table_id=table.id, branch_id=table.branch_id, kind=kind, status="open", ip=ip)
    db.session.add(call)
    db.session.flush()
    audit.log("qr.call", "qr", record_type="table_call", record_id=call.id, branch_id=call.branch_id,
              reference=table.name, username=GUEST, after={"kind": kind})
    return call


def open_calls(actor) -> list[TableCall]:
    return list(db.session.scalars(_scoped(db.select(TableCall).where(TableCall.status == "open")
                                           .order_by(TableCall.id), actor, TableCall.branch_id)))


def get_call_or_404(actor, call_id: int) -> TableCall:
    ids = allowed_branch_ids(actor)
    c = db.session.get(TableCall, call_id)
    if c is None or (ids is not None and c.branch_id not in ids):
        raise NotFoundError("Call not found.")
    return c


def handle_call(actor, call: TableCall) -> None:
    if call.status != "open":
        raise BusinessRuleError("This call has already been handled.")
    call.status, call.handled_by, call.handled_at = "handled", actor.id, datetime.now(UTC)
    audit.log("qr.call.handle", "qr", record_type="table_call", record_id=call.id, branch_id=call.branch_id)


# ============================================================================ staff: menu + tables ==

def menu_items(actor) -> list[InventoryItem]:
    return list(db.session.scalars(db.select(InventoryItem).where(
        InventoryItem.is_active.is_(True), InventoryItem.selling_price.isnot(None)).order_by(InventoryItem.name)))


def set_menu(actor, item: InventoryItem, *, visible: bool, sold_out: bool, description: str) -> None:
    before = {"visible": item.menu_visible, "sold_out": item.menu_sold_out}
    item.menu_visible, item.menu_sold_out = visible, sold_out
    item.menu_description = (description or "").strip()[:300] or None
    audit.log_change("qr.menu_item", "qr", before, {"visible": visible, "sold_out": sold_out},
                     record_type="item", record_id=item.id, reference=item.sku)


def tables_for(actor) -> list[Table]:
    from app.models.pos import Floor
    stmt = db.select(Table).join(Floor, Floor.id == Table.floor_id).where(Table.is_active.is_(True)) \
        .order_by(Floor.name, Table.name)
    return list(db.session.scalars(_scoped(stmt, actor, Table.branch_id)))


def get_table_or_404(actor, table_id: int) -> Table:
    ids = allowed_branch_ids(actor)
    t = db.session.get(Table, table_id)
    if t is None or (ids is not None and t.branch_id not in ids):
        raise NotFoundError("Table not found.")
    return t
