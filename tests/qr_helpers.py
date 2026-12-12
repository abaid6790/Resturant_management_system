"""Shared setup for the QR menu tests."""
from app.extensions import db
from app.models.inventory import InventoryItem
from app.models.pos import ProductModifier, Table
from tests.helpers import post
from tests.report_seed import actor


def qr_setup(app, ids, x, p, *, enable=True, approval=True):
    """Publishes the burger (with a modifier), a bun, a sold-out dish, and creates items that must
    NEVER be visible (unpublished, inactive). Returns plain ids and the table's token."""
    from app.services import qr as qr_svc
    from app.services import settings as settings_svc

    a = actor(app)
    db.session.get(InventoryItem, x["burger"]).tax_rate_pct = None
    keys = ["tax.rate_pct", "qr.enabled", "qr.require_approval"]
    settings_svc.update({"tax.rate_pct": "0", "qr.enabled": "on" if enable else "off",
                         "qr.require_approval": "on" if approval else "off"}, a, keys=keys)

    def item(sku, name, price, **kw):
        it = InventoryItem(sku=sku, name=name, item_type="finished_product", stock_unit_id=x["piece"],
                           selling_price=price, tax_rate_pct="0", **kw)
        db.session.add(it)
        db.session.flush()
        return it

    burger = db.session.get(InventoryItem, x["burger"])
    burger.menu_visible, burger.menu_description = True, "Beef patty, toasted bun"
    bun = db.session.get(InventoryItem, x["bun"])
    bun.selling_price, bun.menu_visible = "0.50", True
    fries = item("FRIES", "Fries", "3.00", menu_visible=True, menu_sold_out=True)
    secret = item("SECRET", "Staff Special", "5.00", menu_visible=False)
    old = item("OLD", "Old Dish", "4.00", menu_visible=True, is_active=False)
    cheese = ProductModifier(item_id=burger.id, name="Extra cheese", price_delta="1.00")
    toast = ProductModifier(item_id=bun.id, name="Toasted", price_delta="0.00")
    db.session.add_all([cheese, toast])
    table = db.session.get(Table, p["table"])
    token = qr_svc.ensure_token(table)
    db.session.commit()
    return {"token": token, "table": table.id, "burger": burger.id, "bun": bun.id, "fries": fries.id,
            "secret": secret.id, "old": old.id, "cheese": cheese.id, "toast": toast.id}


def second_table(app, p, name="T2"):
    from app.models.pos import Floor
    from app.services import qr as qr_svc
    floor = db.session.get(Floor, p["floor"])
    t = Table(floor_id=floor.id, branch_id=floor.branch_id, name=name, capacity=4)
    db.session.add(t)
    db.session.flush()
    token = qr_svc.ensure_token(t)
    db.session.commit()
    return t.id, token


def place(client, token, qty=None, mods=None, note=None, extra=None):
    data = {f"qty_{i}": str(n) for i, n in (qty or {}).items()}
    for item_id, mod_ids in (mods or {}).items():
        data[f"mod_{item_id}"] = [str(m) for m in mod_ids]
    if note is not None:
        data["note"] = note
    data.update(extra or {})
    return post(client, f"/m/{token}/order", data)


def public_id_from(response):
    return response.headers["Location"].rsplit("/", 1)[-1]
