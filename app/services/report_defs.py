"""
Report registry. Every report is a function (actor, Filters) -> list of row dicts, plus column
metadata. The web layer renders, sorts, paginates and exports ANY registered report the same way
(HTML, print, CSV, Excel, PDF), so adding a report never means writing export code.

All figures are aggregated live from the transactional tables, branch-scoped for the caller, so a
report can never disagree with the underlying records (tests reconcile them).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from app.core.dates import as_date
from app.core.money import D, money
from app.extensions import db
from app.models.auth import Branch, User
from app.models.expenses import Expense, ExpenseCategory
from app.models.inventory import (
    InventoryCategory,
    InventoryItem,
    Location,
    StockBalance,
    StockBatch,
    StockMovement,
    UnitOfMeasure,
)
from app.models.pos import (
    CashRegisterSession,
    Customer,
    CustomerLedgerEntry,
    Invoice,
    LoyaltyTransaction,
    Order,
    OrderLine,
    Payment,
    Refund,
    RefundLine,
)
from app.models.purchasing import (
    PurchaseInvoice,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    Supplier,
    SupplierBalance,
    SupplierLedgerEntry,
)
from app.services import dashboard
from app.services import reporting as _r
from app.services import settings as settings_svc

_bf = _r._branch_filter

TEXT, MONEY, QTY, INT, PCT, DATE, DATETIME = "text", "money", "qty", "int", "pct", "date", "datetime"


@dataclass
class Filters:
    date_from: dt.date = field(default_factory=lambda: dt.date.today() - dt.timedelta(days=30))
    date_to: dt.date = field(default_factory=dt.date.today)
    branch_id: int | None = None
    category_id: int | None = None
    item_id: int | None = None
    supplier_id: int | None = None
    customer_id: int | None = None
    user_id: int | None = None
    status: str = ""
    q: str = ""
    order_type: str = ""
    method: str = ""

    @classmethod
    def from_args(cls, args):
        today = dt.date.today()

        def num(k):
            v = args.get(k, "")
            return int(v) if str(v).isdigit() else None

        return cls(date_from=as_date(args.get("from")) or today - dt.timedelta(days=30),
                   date_to=as_date(args.get("to")) or today, branch_id=num("branch_id"),
                   category_id=num("category_id"), item_id=num("item_id"),
                   supplier_id=num("supplier_id"), customer_id=num("customer_id"),
                   user_id=num("user_id"), status=(args.get("status") or "").strip(),
                   q=(args.get("q") or "").strip())


def col(key, label, kind=TEXT, total=False):
    return {"key": key, "label": label, "kind": kind, "total": total}


@dataclass
class ReportDef:
    key: str
    title: str
    group: str
    description: str
    columns: list
    fn: object
    permission: str = "reports.view"
    filters: tuple = ("date", "branch")
    default_sort: str | None = None
    default_dir: str = "asc"


REGISTRY: dict[str, ReportDef] = {}


def register(key, title, group, description, columns, *, permission="reports.view",
             filters=("date", "branch"), sort=None, direction="asc"):
    def deco(fn):
        REGISTRY[key] = ReportDef(key, title, group, description, columns, fn, permission, filters,
                                  sort, direction)
        return fn
    return deco


def _ic(f):
    """Employee / order-type / payment-method conditions on Invoice (see reporting.invoice_conditions)."""
    return _r.invoice_conditions(f.user_id, f.order_type, f.method)


def _rc(f):
    return _r.refund_invoice_condition(_ic(f))


def _day(column):
    return db.func.date(column)


def _between(column, f):
    d = _day(column)
    return [d >= f.date_from, d <= f.date_to]


def _pct(num, den):
    return money(D(num) / D(den) * 100) if den and D(den) != 0 else D("0.00")


# ============================================================================== sales ===========

def _period_label(value, period):
    d = value.date() if hasattr(value, "date") else value
    return {"year": f"{d.year}", "month": f"{d.year}-{d.month:02d}"}.get(period, d.isoformat())


def _sales_by_period(period):
    def run(actor, f):
        trunc_i = db.func.date_trunc(period, Invoice.created_at)
        q = _bf(db.select(trunc_i, db.func.count(Invoice.id), db.func.sum(Invoice.subtotal),
                          db.func.sum(Invoice.discount_total), db.func.sum(Invoice.tax_total),
                          db.func.sum(Invoice.service_charge_total),
                          db.func.sum(Invoice.delivery_charge_total), db.func.sum(Invoice.total))
                .where(*_between(Invoice.created_at, f), *_ic(f)).group_by(trunc_i), Invoice.branch_id,
                actor, f.branch_id)
        rows = {}
        for t, n, sub, disc, tax, sc, dl, tot in db.session.execute(q):
            k = _period_label(t, period)
            rows[k] = {"period": k, "orders": n, "subtotal": money(sub or 0), "discounts": money(disc or 0),
                       "tax": money(tax or 0), "service": money(sc or 0), "delivery": money(dl or 0),
                       "gross_sales": money(tot or 0), "refunds": D("0.00")}
        trunc_r = db.func.date_trunc(period, Refund.created_at)
        rq = _bf(db.select(trunc_r, db.func.sum(Refund.total_amount))
                 .where(*_between(Refund.created_at, f), *_rc(f)).group_by(trunc_r), Refund.branch_id, actor,
                 f.branch_id)
        for t, tot in db.session.execute(rq):
            k = _period_label(t, period)
            rows.setdefault(k, {"period": k, "orders": 0, "subtotal": D("0.00"), "discounts": D("0.00"),
                                "tax": D("0.00"), "service": D("0.00"), "delivery": D("0.00"),
                                "gross_sales": D("0.00"), "refunds": D("0.00")})["refunds"] = money(tot or 0)
        out = sorted(rows.values(), key=lambda r: r["period"])
        for r in out:
            r["net_sales"] = money(r["gross_sales"] - r["refunds"])
        return out
    return run


_PERIOD_COLS = [col("period", "Period"), col("orders", "Orders", INT, True),
                col("subtotal", "Subtotal", MONEY, True), col("discounts", "Discounts", MONEY, True),
                col("tax", "Tax", MONEY, True), col("service", "Service charge", MONEY, True),
                col("delivery", "Delivery", MONEY, True), col("gross_sales", "Total billed", MONEY, True),
                col("refunds", "Refunds", MONEY, True), col("net_sales", "Net sales", MONEY, True)]
for _p, _t in (("day", "Daily"), ("week", "Weekly"), ("month", "Monthly"), ("year", "Yearly")):
    register(f"sales_{_p}", f"{_t} sales", "Sales", f"Billed sales, refunds and net sales by {_p}.",
             _PERIOD_COLS, sort="period")(_sales_by_period(_p))


def _product_rows(actor, f, by_category=False):
    day = _day(Invoice.created_at)
    cat = db.func.coalesce(InventoryCategory.name, "Uncategorised")
    cols = ([cat] if by_category else [InventoryItem.id, InventoryItem.name, InventoryItem.sku, cat])
    q = (db.select(*cols, db.func.sum(OrderLine.quantity), db.func.sum(OrderLine.final_net_amount),
                   db.func.sum(OrderLine.final_tax_amount), db.func.sum(OrderLine.cogs_amount))
         .select_from(OrderLine).join(InventoryItem, InventoryItem.id == OrderLine.item_id)
         .outerjoin(InventoryCategory, InventoryCategory.id == InventoryItem.category_id)
         .join(Order, Order.id == OrderLine.order_id).join(Invoice, Invoice.order_id == Order.id)
         .where(day >= f.date_from, day <= f.date_to, *_ic(f)).group_by(*cols))
    if f.category_id:
        q = q.where(InventoryItem.category_id == f.category_id)
    if f.item_id:
        q = q.where(InventoryItem.id == f.item_id)
    q = _bf(q, Order.branch_id, actor, f.branch_id)
    out = []
    for row in db.session.execute(q):
        *keys, qty, net, tax, cogs = row
        net, cogs = money(net or 0), money(cogs or 0)
        base = ({"category": keys[0]} if by_category
                else {"name": keys[1], "sku": keys[2], "category": keys[3]})
        out.append({**base, "qty": D(qty or 0), "net_sales": net, "tax": money(tax or 0), "cogs": cogs,
                    "gross_profit": money(net - cogs), "margin_pct": _pct(net - cogs, net),
                    "food_cost_pct": _pct(cogs, net)})
    return out


_PROD = [col("name", "Product"), col("sku", "SKU"), col("category", "Category"), col("qty", "Qty sold", QTY, True),
         col("net_sales", "Net sales", MONEY, True)]
_MARGIN = [col("cogs", "Cost of goods", MONEY, True), col("gross_profit", "Gross profit", MONEY, True),
           col("margin_pct", "Margin %", PCT)]


@register("sales_by_product", "Sales by product", "Sales",
          "Net sales per product (after discounts, before refunds), with cost and profit.",
          _PROD + [col("tax", "Tax", MONEY, True)] + _MARGIN, filters=("date", "branch", "category", "item"),
          sort="net_sales", direction="desc")
def sales_by_product(actor, f):
    return _product_rows(actor, f)


@register("sales_by_category", "Sales by category", "Sales", "Net sales per item category.",
          [col("category", "Category"), col("qty", "Qty sold", QTY, True), col("net_sales", "Net sales", MONEY, True),
           col("tax", "Tax", MONEY, True)] + _MARGIN, sort="net_sales", direction="desc")
def sales_by_category(actor, f):
    return _product_rows(actor, f, by_category=True)


@register("gross_margin", "Gross margin", "Finance", "Which products earn the most (and least) on each sale.",
          _PROD + _MARGIN, permission="reports.financial", filters=("date", "branch", "category", "item"),
          sort="margin_pct", direction="desc")
def gross_margin(actor, f):
    return _product_rows(actor, f)


@register("food_cost", "Food cost", "Finance", "Cost of goods as a share of net sales, per product.",
          [col("name", "Product"), col("category", "Category"), col("net_sales", "Net sales", MONEY, True),
           col("cogs", "Cost of goods", MONEY, True), col("food_cost_pct", "Food cost %", PCT)],
          permission="reports.financial", filters=("date", "branch", "category", "item"),
          sort="food_cost_pct", direction="desc")
def food_cost(actor, f):
    return _product_rows(actor, f)


@register("sales_by_branch", "Sales by branch", "Sales", "Billed sales per branch.",
          [col("branch", "Branch"), col("orders", "Orders", INT, True), col("gross_sales", "Total billed", MONEY, True),
           col("discounts", "Discounts", MONEY, True), col("tax", "Tax", MONEY, True)],
          filters=("date",), sort="gross_sales", direction="desc")
def sales_by_branch(actor, f):
    q = _bf(db.select(Branch.name, db.func.count(Invoice.id), db.func.sum(Invoice.total),
                      db.func.sum(Invoice.discount_total), db.func.sum(Invoice.tax_total))
            .join(Invoice, Invoice.branch_id == Branch.id).where(*_between(Invoice.created_at, f), *_ic(f))
            .group_by(Branch.name), Invoice.branch_id, actor, f.branch_id)
    return [{"branch": n, "orders": c, "gross_sales": money(t or 0), "discounts": money(d or 0),
             "tax": money(x or 0)} for n, c, t, d, x in db.session.execute(q)]


@register("sales_by_employee", "Sales by employee", "Sales", "Orders and sales per server/cashier.",
          [col("employee", "Employee"), col("orders", "Orders", INT, True), col("total", "Total sales", MONEY, True)],
          sort="total", direction="desc")
def sales_by_employee(actor, f):
    return [{"employee": r["user"].full_name if r["user"] else "Unassigned", "orders": r["order_count"],
             "total": r["total"]} for r in _r.sales_by_employee(
                 actor, branch_id=f.branch_id, date_from=f.date_from, date_to=f.date_to, invoice_conds=_ic(f))]


@register("sales_by_order_type", "Sales by order type", "Sales", "Dine-in, takeaway and delivery.",
          [col("order_type", "Order type"), col("orders", "Orders", INT, True), col("total", "Total billed", MONEY, True)],
          sort="total", direction="desc")
def sales_by_order_type(actor, f):
    q = _bf(db.select(Order.order_type, db.func.count(Invoice.id), db.func.sum(Invoice.total))
            .join(Invoice, Invoice.order_id == Order.id).where(*_between(Invoice.created_at, f), *_ic(f))
            .group_by(Order.order_type), Order.branch_id, actor, f.branch_id)
    return [{"order_type": t.replace("_", " ").capitalize(), "orders": c, "total": money(s or 0)}
            for t, c, s in db.session.execute(q)]


@register("sales_by_payment_method", "Sales by payment method", "Sales", "Money received per payment method.",
          [col("method", "Method"), col("payments", "Payments", INT, True), col("amount", "Amount", MONEY, True)],
          sort="amount", direction="desc")
def sales_by_payment_method(actor, f):
    q = _bf(db.select(Payment.method, db.func.count(Payment.id), db.func.sum(Payment.amount))
            .join(Invoice, Invoice.id == Payment.invoice_id)
            .where(*_between(Invoice.created_at, f), *_ic(f), *([Payment.method == f.method] if f.method else []))
            .group_by(Payment.method), Invoice.branch_id, actor, f.branch_id)
    return [{"method": m.replace("_", " ").capitalize(), "payments": c, "amount": money(a or 0)}
            for m, c, a in db.session.execute(q)]


@register("discounts", "Discounts", "Sales", "Every invoice that had a discount, and why.",
          [col("invoice", "Invoice"), col("date", "Date", DATE), col("order", "Order"), col("by", "Staff"),
           col("reason", "Reason"), col("discount", "Discount", MONEY, True), col("total", "Billed", MONEY, True)],
          sort="date", direction="desc")
def discounts(actor, f):
    q = _bf(db.select(Invoice, Order, User.full_name).join(Order, Order.id == Invoice.order_id)
            .outerjoin(User, User.id == Order.server_id)
            .where(Invoice.discount_total > 0, *_between(Invoice.created_at, f), *_ic(f)),
            Invoice.branch_id, actor, f.branch_id)
    return [{"invoice": i.invoice_number, "date": i.created_at.date(), "order": o.order_number,
             "by": n or "", "reason": o.discount_reason or "", "discount": money(i.discount_total),
             "total": money(i.total)} for i, o, n in db.session.execute(q)]


@register("refunds", "Refunds", "Sales", "Refunds issued to customers.",
          [col("refund", "Refund"), col("invoice", "Invoice"), col("date", "Date", DATE), col("reason", "Reason"),
           col("net", "Net", MONEY, True), col("tax", "Tax", MONEY, True), col("total", "Total", MONEY, True)],
          sort="date", direction="desc")
def refunds(actor, f):
    q = _bf(db.select(Refund, Invoice.invoice_number).join(Invoice, Invoice.id == Refund.invoice_id)
            .where(*_between(Refund.created_at, f), *_rc(f)), Refund.branch_id, actor, f.branch_id)
    return [{"refund": r.refund_number, "invoice": n, "date": r.created_at.date(), "reason": r.reason,
             "net": money(r.net_amount), "tax": money(r.tax_amount), "total": money(r.total_amount)}
            for r, n in db.session.execute(q)]


@register("profit", "Profit and loss by day", "Finance", "Net sales, cost, expenses and profit for each day.",
          [col("date", "Date", DATE), col("net_sales", "Net sales", MONEY, True), col("cogs", "COGS", MONEY, True),
           col("gross_profit", "Gross profit", MONEY, True), col("gross_margin_pct", "Margin %", PCT),
           col("expenses", "Expenses", MONEY, True), col("net_profit", "Net profit", MONEY, True)],
          permission="reports.financial", sort="date")
def profit(actor, f):
    return dashboard.daily_series(actor, branch_id=f.branch_id, date_from=f.date_from, date_to=f.date_to)


@register("revenue", "Revenue", "Finance", "Revenue per day: billed, refunded and net.",
          [col("date", "Date", DATE), col("gross_sales", "Billed", MONEY, True), col("refunds", "Refunds", MONEY, True),
           col("net_sales", "Net revenue", MONEY, True)], permission="reports.financial", sort="date")
def revenue(actor, f):
    return dashboard.daily_series(actor, branch_id=f.branch_id, date_from=f.date_from, date_to=f.date_to,
                                  invoice_conds=_ic(f), include_expenses=False)


@register("tax", "Tax", "Finance", "Tax collected, less tax refunded, per day.",
          [col("date", "Date", DATE), col("invoices", "Invoices", INT, True), col("collected", "Tax collected", MONEY, True),
           col("refunded", "Tax refunded", MONEY, True), col("net_tax", "Net tax", MONEY, True)],
          permission="reports.financial", sort="date")
def tax(actor, f):
    d = _day(Invoice.created_at)
    rows = {}
    q = _bf(db.select(d, db.func.count(Invoice.id), db.func.sum(Invoice.tax_total)).where(*_between(Invoice.created_at, f), *_ic(f))
            .group_by(d), Invoice.branch_id, actor, f.branch_id)
    for day, n, t in db.session.execute(q):
        rows[day] = {"date": day, "invoices": n, "collected": money(t or 0), "refunded": D("0.00")}
    rd = _day(Refund.created_at)
    rq = _bf(db.select(rd, db.func.sum(RefundLine.tax_amount)).join(Refund).where(*_between(Refund.created_at, f), *_rc(f))
             .group_by(rd), Refund.branch_id, actor, f.branch_id)
    for day, t in db.session.execute(rq):
        rows.setdefault(day, {"date": day, "invoices": 0, "collected": D("0.00"), "refunded": D("0.00")})["refunded"] = money(t or 0)
    out = sorted(rows.values(), key=lambda r: r["date"])
    for r in out:
        r["net_tax"] = money(r["collected"] - r["refunded"])
    return out


@register("cash_register", "Cash register", "Finance", "Register sessions with expected cash, counted cash and variance.",
          [col("location", "Location"), col("opened", "Opened", DATETIME), col("closed", "Closed", DATETIME),
           col("float", "Opening float", MONEY, True), col("expected", "Expected", MONEY, True),
           col("counted", "Counted", MONEY, True), col("variance", "Variance", MONEY, True), col("status", "Status")],
          sort="opened", direction="desc")
def cash_register(actor, f):
    q = _bf(db.select(CashRegisterSession, Location.name).join(Location, Location.id == CashRegisterSession.location_id)
            .where(*_between(CashRegisterSession.opened_at, f)), CashRegisterSession.branch_id, actor, f.branch_id)
    return [{"location": n, "opened": s.opened_at, "closed": s.closed_at, "float": money(s.opening_float),
             "expected": money(s.expected_cash) if s.expected_cash is not None else None,
             "counted": money(s.counted_cash) if s.counted_cash is not None else None,
             "variance": money(s.variance) if s.variance is not None else None, "status": s.status}
            for s, n in db.session.execute(q)]


# ============================================================================== inventory ========

def _stock_rows(actor, f):
    q = (db.select(StockBalance, InventoryItem, Location, UnitOfMeasure.code,
                   db.func.coalesce(InventoryCategory.name, "Uncategorised"))
         .join(InventoryItem, InventoryItem.id == StockBalance.item_id)
         .join(Location, Location.id == StockBalance.location_id)
         .join(UnitOfMeasure, UnitOfMeasure.id == InventoryItem.stock_unit_id)
         .outerjoin(InventoryCategory, InventoryCategory.id == InventoryItem.category_id)
         .where(InventoryItem.is_active.is_(True)).order_by(InventoryItem.name))
    if f.category_id:
        q = q.where(InventoryItem.category_id == f.category_id)
    if f.item_id:
        q = q.where(InventoryItem.id == f.item_id)
    q = _bf(q, Location.branch_id, actor, f.branch_id)
    out = []
    for bal, item, loc, unit, cat in db.session.execute(q):
        qty = D(bal.qty)
        status = ("Out of stock" if qty <= 0 else
                  "Low" if D(item.reorder_level) > 0 and qty <= D(item.reorder_level) else "OK")
        out.append({"sku": item.sku, "item": item.name, "category": cat, "location": loc.name, "qty": qty,
                    "unit": unit, "min_stock": D(item.min_stock), "reorder_level": D(item.reorder_level),
                    "status": status})
    return out


_STOCK_COLS = [col("sku", "SKU"), col("item", "Item"), col("category", "Category"), col("location", "Location"),
               col("qty", "On hand", QTY), col("unit", "Unit"), col("min_stock", "Minimum", QTY),
               col("reorder_level", "Reorder level", QTY), col("status", "Status")]


@register("current_stock", "Current stock", "Inventory", "What is on hand, by item and location.", _STOCK_COLS,
          filters=("branch", "category", "item", "status"), sort="item")
def current_stock(actor, f):
    rows = _stock_rows(actor, f)
    return [r for r in rows if not f.status or r["status"].lower().startswith(f.status.lower())]


@register("low_stock", "Low stock", "Inventory", "Items at or below their reorder level, or out of stock.", _STOCK_COLS,
          filters=("branch", "category"), sort="qty")
def low_stock(actor, f):
    return [r for r in _stock_rows(actor, f) if r["status"] != "OK"]


@register("stock_valuation", "Stock valuation", "Inventory", "Value of stock on hand, from the FIFO cost layers.",
          [col("sku", "SKU"), col("item", "Item"), col("location", "Location"), col("qty", "On hand", QTY, True),
           col("avg_cost", "Average cost", MONEY), col("value", "Value", MONEY, True)],
          permission="reports.financial", filters=("branch", "category", "item"), sort="value", direction="desc")
def stock_valuation(actor, f):
    q = (db.select(InventoryItem.sku, InventoryItem.name, Location.name, db.func.sum(StockBatch.qty_remaining),
                   db.func.sum(StockBatch.qty_remaining * StockBatch.unit_cost))
         .join(StockBatch, StockBatch.item_id == InventoryItem.id)
         .join(Location, Location.id == StockBatch.location_id).where(StockBatch.qty_remaining > 0)
         .group_by(InventoryItem.sku, InventoryItem.name, Location.name))
    if f.category_id:
        q = q.where(InventoryItem.category_id == f.category_id)
    if f.item_id:
        q = q.where(InventoryItem.id == f.item_id)
    q = _bf(q, Location.branch_id, actor, f.branch_id)
    out = []
    for sku, name, loc, qty, value in db.session.execute(q):
        qty, value = D(qty or 0), D(value or 0)
        out.append({"sku": sku, "item": name, "location": loc, "qty": qty,
                    "avg_cost": money(value / qty) if qty else D("0.00"), "value": money(value)})
    return out


def _movements(actor, f, types, *, negate=False):
    q = (db.select(StockMovement, InventoryItem.name, Location.name, User.full_name)
         .join(InventoryItem, InventoryItem.id == StockMovement.item_id)
         .join(Location, Location.id == StockMovement.location_id)
         .outerjoin(User, User.id == StockMovement.user_id)
         .where(*_between(StockMovement.created_at, f)).order_by(StockMovement.id.desc()))
    if types:
        q = q.where(StockMovement.movement_type.in_(types))
    if f.item_id:
        q = q.where(StockMovement.item_id == f.item_id)
    if f.user_id:
        q = q.where(StockMovement.user_id == f.user_id)
    q = _bf(q, StockMovement.branch_id, actor, f.branch_id)
    out = []
    for m, item, loc, user in db.session.execute(q):
        qty = D(m.qty)
        shown = -qty if negate else qty
        out.append({"date": m.created_at, "item": item, "location": loc,
                    "type": m.movement_type.replace("_", " "), "qty": shown,
                    "unit_cost": D(m.unit_cost), "value": money(abs(qty) * D(m.unit_cost)),
                    "balance": D(m.new_balance), "reason": m.reason or "", "user": user or ""})
    return out


_MOVE_COLS = [col("date", "When", DATETIME), col("item", "Item"), col("location", "Location"), col("type", "Type"),
              col("qty", "Qty", QTY, True), col("unit_cost", "Unit cost", MONEY), col("value", "Value", MONEY, True),
              col("balance", "Balance after", QTY), col("reason", "Reason"), col("user", "User")]


@register("stock_movements", "Stock movements", "Inventory", "Every stock change, in order (the ledger).",
          _MOVE_COLS, filters=("date", "branch", "item"), sort="date", direction="desc")
def stock_movements(actor, f):
    return _movements(actor, f, None)


@register("wastage", "Wastage", "Inventory", "Stock written off as wasted, with its cost.", _MOVE_COLS,
          filters=("date", "branch", "item"), sort="date", direction="desc")
def wastage(actor, f):
    return _movements(actor, f, ("wastage",), negate=True)


@register("stock_adjustments", "Stock adjustments", "Inventory", "Manual stock corrections.", _MOVE_COLS,
          filters=("date", "branch", "item"), sort="date", direction="desc")
def stock_adjustments(actor, f):
    return _movements(actor, f, ("adjustment_in", "adjustment_out"))


@register("stock_transfers", "Stock transfers", "Inventory", "Both legs of every transfer between locations.",
          _MOVE_COLS, filters=("date", "branch", "item"), sort="date", direction="desc")
def stock_transfers(actor, f):
    return _movements(actor, f, ("transfer_out", "transfer_in"))


def _batch_rows(actor, f):
    today = dt.date.today()
    warn = int(settings_svc.get("inventory.expiry_warning_days"))
    q = (db.select(StockBatch, InventoryItem.name, Location.name)
         .join(InventoryItem, InventoryItem.id == StockBatch.item_id)
         .join(Location, Location.id == StockBatch.location_id).where(StockBatch.qty_remaining > 0))
    if f.item_id:
        q = q.where(StockBatch.item_id == f.item_id)
    q = _bf(q, Location.branch_id, actor, f.branch_id)
    out = []
    for b, item, loc in db.session.execute(q):
        days = (b.expiry_date - today).days if b.expiry_date else None
        status = ("No expiry" if days is None else "Expired" if days < 0 else
                  "Expiring soon" if days <= warn else "OK")
        out.append({"item": item, "location": loc, "batch": b.batch_no, "received": b.received_at.date(),
                    "expiry": b.expiry_date, "days_left": days, "qty_received": D(b.qty_received),
                    "qty": D(b.qty_remaining), "unit_cost": D(b.unit_cost),
                    "value": money(D(b.qty_remaining) * D(b.unit_cost)), "source": b.source_type,
                    "status": status})
    return out


@register("batches", "Batches and lots", "Inventory", "Every cost layer still on hand.",
          [col("item", "Item"), col("location", "Location"), col("batch", "Batch"), col("received", "Received", DATE),
           col("expiry", "Expires", DATE), col("qty_received", "Received qty", QTY), col("qty", "Remaining", QTY, True),
           col("unit_cost", "Unit cost", MONEY), col("value", "Value", MONEY, True), col("source", "Source")],
          filters=("branch", "item"), sort="received")
def batches(actor, f):
    return _batch_rows(actor, f)


@register("expiry", "Expiry", "Inventory", "Batches that have expired or will soon.",
          [col("item", "Item"), col("location", "Location"), col("batch", "Batch"), col("expiry", "Expires", DATE),
           col("days_left", "Days left", INT), col("qty", "Qty", QTY, True), col("value", "Value", MONEY, True),
           col("status", "Status")], filters=("branch", "item", "status"), sort="expiry")
def expiry(actor, f):
    rows = [r for r in _batch_rows(actor, f) if r["expiry"] is not None]
    return [r for r in rows if not f.status or r["status"].lower().startswith(f.status.lower())]


# ============================================================================== purchasing =======

@register("purchases", "Purchase orders", "Purchasing", "Orders placed with suppliers and their value.",
          [col("po", "PO"), col("date", "Date", DATE), col("supplier", "Supplier"), col("branch", "Branch"),
           col("status", "Status"), col("value", "Ordered value", MONEY, True)],
          filters=("date", "branch", "supplier", "status"), sort="date", direction="desc")
def purchases(actor, f):
    q = (db.select(PurchaseOrder, Supplier.name, Branch.name,
                   db.func.coalesce(db.func.sum(PurchaseOrderLine.quantity_ordered * PurchaseOrderLine.unit_cost), 0))
         .join(Supplier, Supplier.id == PurchaseOrder.supplier_id)
         .join(Branch, Branch.id == PurchaseOrder.branch_id)
         .outerjoin(PurchaseOrderLine, PurchaseOrderLine.po_id == PurchaseOrder.id)
         .where(PurchaseOrder.order_date >= f.date_from, PurchaseOrder.order_date <= f.date_to)
         .group_by(PurchaseOrder.id, Supplier.name, Branch.name))
    if f.supplier_id:
        q = q.where(PurchaseOrder.supplier_id == f.supplier_id)
    if f.status:
        q = q.where(PurchaseOrder.status == f.status)
    q = _bf(q, PurchaseOrder.branch_id, actor, f.branch_id)
    return [{"po": po.po_number, "date": po.order_date, "supplier": s, "branch": b,
             "status": po.status.replace("_", " "), "value": money(v)} for po, s, b, v in db.session.execute(q)]


@register("supplier_purchases", "Purchases by supplier", "Purchasing", "Invoiced purchases per supplier.",
          [col("supplier", "Supplier"), col("invoices", "Invoices", INT, True), col("subtotal", "Subtotal", MONEY, True),
           col("discount", "Discount", MONEY, True), col("tax", "Tax", MONEY, True), col("total", "Total", MONEY, True)],
          filters=("date", "branch", "supplier"), sort="total", direction="desc")
def supplier_purchases(actor, f):
    q = (db.select(Supplier.name, db.func.count(PurchaseInvoice.id), db.func.sum(PurchaseInvoice.subtotal),
                   db.func.sum(PurchaseInvoice.discount_total), db.func.sum(PurchaseInvoice.tax_total),
                   db.func.sum(PurchaseInvoice.total))
         .join(PurchaseInvoice, PurchaseInvoice.supplier_id == Supplier.id)
         .where(PurchaseInvoice.invoice_date >= f.date_from, PurchaseInvoice.invoice_date <= f.date_to)
         .group_by(Supplier.name))
    if f.supplier_id:
        q = q.where(Supplier.id == f.supplier_id)
    q = _bf(q, PurchaseInvoice.branch_id, actor, f.branch_id)
    return [{"supplier": n, "invoices": c, "subtotal": money(s or 0), "discount": money(d or 0),
             "tax": money(t or 0), "total": money(tot or 0)} for n, c, s, d, t, tot in db.session.execute(q)]


@register("purchase_returns", "Purchase returns", "Purchasing", "Stock returned to suppliers.",
          [col("date", "Date", DATE), col("supplier", "Supplier"), col("reason", "Reason"),
           col("total", "Credit value", MONEY, True)], filters=("date", "branch", "supplier"),
          sort="date", direction="desc")
def purchase_returns(actor, f):
    q = (db.select(PurchaseReturn, Supplier.name).join(Supplier, Supplier.id == PurchaseReturn.supplier_id)
         .where(*_between(PurchaseReturn.created_at, f)))
    if f.supplier_id:
        q = q.where(PurchaseReturn.supplier_id == f.supplier_id)
    q = _bf(q, PurchaseReturn.branch_id, actor, f.branch_id)
    return [{"date": r.created_at.date(), "supplier": n, "reason": r.reason, "total": money(r.total)}
            for r, n in db.session.execute(q)]


@register("suppliers", "Suppliers", "Purchasing", "Suppliers, what was bought and what is still owed.",
          [col("code", "Code"), col("supplier", "Supplier"), col("terms", "Terms (days)", INT),
           col("purchases", "Invoiced in period", MONEY, True), col("owed", "Owed now", MONEY, True),
           col("status", "Status")], filters=("date", "supplier"), sort="owed", direction="desc")
def suppliers(actor, f):
    q = (db.select(Supplier, db.func.coalesce(SupplierBalance.balance, 0))
         .outerjoin(SupplierBalance, SupplierBalance.supplier_id == Supplier.id).order_by(Supplier.name))
    if f.supplier_id:
        q = q.where(Supplier.id == f.supplier_id)
    inv = dict(db.session.execute(_bf(
        db.select(PurchaseInvoice.supplier_id, db.func.sum(PurchaseInvoice.total))
        .where(PurchaseInvoice.invoice_date >= f.date_from, PurchaseInvoice.invoice_date <= f.date_to)
        .group_by(PurchaseInvoice.supplier_id), PurchaseInvoice.branch_id, actor, f.branch_id)).all())
    return [{"code": s.code, "supplier": s.name, "terms": s.payment_terms_days, "purchases": money(inv.get(s.id, 0)),
             "owed": money(bal), "status": "Active" if s.is_active else "Inactive"}
            for s, bal in db.session.execute(q)]


@register("supplier_ledger", "Supplier ledger", "Purchasing", "Invoices, payments and returns per supplier.",
          [col("date", "When", DATETIME), col("supplier", "Supplier"), col("type", "Type"),
           col("amount", "Amount", MONEY, True), col("balance", "Balance after", MONEY), col("notes", "Notes")],
          filters=("date", "branch", "supplier"), sort="date", direction="desc")
def supplier_ledger(actor, f):
    q = (db.select(SupplierLedgerEntry, Supplier.name).join(Supplier, Supplier.id == SupplierLedgerEntry.supplier_id)
         .where(*_between(SupplierLedgerEntry.created_at, f)).order_by(SupplierLedgerEntry.id.desc()))
    if f.supplier_id:
        q = q.where(SupplierLedgerEntry.supplier_id == f.supplier_id)
    q = _bf(q, SupplierLedgerEntry.branch_id, actor, f.branch_id)
    return [{"date": e.created_at, "supplier": n, "type": e.entry_type, "amount": money(e.amount),
             "balance": money(e.new_balance), "notes": e.notes or ""} for e, n in db.session.execute(q)]


# ============================================================================== finance/people ===

@register("expenses", "Expenses", "Finance", "Money spent, by category.",
          [col("date", "Date", DATE), col("category", "Category"), col("branch", "Branch"), col("method", "Method"),
           col("amount", "Amount", MONEY, True), col("description", "Description")],
          sort="date", direction="desc")
def expenses(actor, f):
    q = (db.select(Expense, ExpenseCategory.name, Branch.name).join(ExpenseCategory, ExpenseCategory.id == Expense.category_id)
         .join(Branch, Branch.id == Expense.branch_id)
         .where(Expense.expense_date >= f.date_from, Expense.expense_date <= f.date_to))
    if f.user_id:
        q = q.where(Expense.recorded_by == f.user_id)
    q = _bf(q, Expense.branch_id, actor, f.branch_id)
    return [{"date": e.expense_date, "category": c, "branch": b, "method": e.method.replace("_", " "),
             "amount": money(e.amount), "description": e.description or ""} for e, c, b in db.session.execute(q)]


@register("employees", "Employees", "People", "Staff, hours worked and sales taken in the period.",
          [col("name", "Employee"), col("position", "Position"), col("branch", "Branch"), col("hours", "Hours", QTY, True),
           col("orders", "Orders", INT, True), col("sales", "Sales", MONEY, True), col("status", "Status")],
          sort="name")
def employees(actor, f):
    from app.models.hr import AttendanceRecord, Employee
    q = db.select(Employee, Branch.name).join(Branch, Branch.id == Employee.branch_id)
    if f.user_id:
        q = q.where(Employee.user_id == f.user_id)
    q = _bf(q, Employee.branch_id, actor, f.branch_id)
    hours = {}
    aq = _bf(db.select(AttendanceRecord).where(*_between(AttendanceRecord.clock_in, f),
                                               AttendanceRecord.clock_out.isnot(None)),
             AttendanceRecord.branch_id, actor, f.branch_id)
    for rec in db.session.scalars(aq):
        hours[rec.employee_id] = hours.get(rec.employee_id, D(0)) + D(
            str(round((rec.clock_out - rec.clock_in).total_seconds() / 3600, 2)))
    sales = {r["user"].id: r for r in _r.sales_by_employee(actor, branch_id=f.branch_id, date_from=f.date_from,
                                                           date_to=f.date_to) if r["user"]}
    out = []
    for e, b in db.session.execute(q):
        s = sales.get(e.user_id)
        out.append({"name": e.full_name, "position": e.position or "", "branch": b,
                    "hours": hours.get(e.id, D(0)), "orders": s["order_count"] if s else 0,
                    "sales": s["total"] if s else D("0.00"), "status": "Active" if e.is_active else "Inactive"})
    return out


@register("attendance", "Attendance", "People", "Clock-in and clock-out records.",
          [col("employee", "Employee"), col("branch", "Branch"), col("clock_in", "Clock in", DATETIME),
           col("clock_out", "Clock out", DATETIME), col("hours", "Hours", QTY, True)],
          sort="clock_in", direction="desc")
def attendance(actor, f):
    from app.models.hr import AttendanceRecord, Employee
    q = (db.select(AttendanceRecord, Employee.full_name, Branch.name)
         .join(Employee, Employee.id == AttendanceRecord.employee_id).join(Branch, Branch.id == AttendanceRecord.branch_id)
         .where(*_between(AttendanceRecord.clock_in, f)))
    if f.user_id:
        q = q.where(Employee.user_id == f.user_id)
    q = _bf(q, AttendanceRecord.branch_id, actor, f.branch_id)
    return [{"employee": n, "branch": b, "clock_in": r.clock_in, "clock_out": r.clock_out,
             "hours": D(str(round((r.clock_out - r.clock_in).total_seconds() / 3600, 2))) if r.clock_out else None}
            for r, n, b in db.session.execute(q)]


@register("shifts", "Shifts", "People", "Who is scheduled when, and whether they worked it.",
          [col("date", "Date", DATE), col("shift", "Shift"), col("time", "Time"), col("employee", "Employee"),
           col("branch", "Branch"), col("status", "Status")], sort="date", direction="desc")
def shifts(actor, f):
    from app.models.hr import Employee, Shift, ShiftAssignment
    q = (db.select(ShiftAssignment, Shift, Employee.full_name, Branch.name)
         .join(Shift, Shift.id == ShiftAssignment.shift_id).join(Employee, Employee.id == ShiftAssignment.employee_id)
         .join(Branch, Branch.id == Shift.branch_id)
         .where(ShiftAssignment.work_date >= f.date_from, ShiftAssignment.work_date <= f.date_to))
    if f.user_id:
        q = q.where(Employee.user_id == f.user_id)
    q = _bf(q, Shift.branch_id, actor, f.branch_id)
    return [{"date": a.work_date, "shift": s.name, "time": f"{s.start_time:%H:%M}-{s.end_time:%H:%M}",
             "employee": n, "branch": b, "status": a.status} for a, s, n, b in db.session.execute(q)]


@register("customers", "Customers", "Customers", "Customers, what they spent, what they owe and their points.",
          [col("name", "Customer"), col("phone", "Phone"), col("orders", "Orders", INT, True),
           col("spent", "Spent", MONEY, True), col("owed", "Owes now", MONEY, True), col("points", "Points", INT, True)],
          filters=("date", "branch", "customer"), sort="spent", direction="desc")
def customers(actor, f):
    spent = {}
    sq = _bf(db.select(Order.customer_id, db.func.count(Invoice.id), db.func.sum(Invoice.total))
             .join(Invoice, Invoice.order_id == Order.id).where(Order.customer_id.isnot(None), *_between(Invoice.created_at, f))
             .group_by(Order.customer_id), Order.branch_id, actor, f.branch_id)
    for cid, n, t in db.session.execute(sq):
        spent[cid] = (n, money(t or 0))
    owed = dict(db.session.execute(_bf(
        db.select(CustomerLedgerEntry.customer_id, db.func.sum(CustomerLedgerEntry.amount))
        .group_by(CustomerLedgerEntry.customer_id), CustomerLedgerEntry.branch_id, actor, f.branch_id)).all())
    q = db.select(Customer).order_by(Customer.name)
    if f.customer_id:
        q = q.where(Customer.id == f.customer_id)
    return [{"name": c.name, "phone": c.phone or "", "orders": spent.get(c.id, (0, 0))[0],
             "spent": money(spent.get(c.id, (0, 0))[1]), "owed": money(owed.get(c.id, 0)), "points": c.loyalty_points}
            for c in db.session.scalars(q)]


@register("customer_ledger", "Customer ledger", "Customers", "Credit sales, payments and refunds per customer.",
          [col("date", "When", DATETIME), col("customer", "Customer"), col("type", "Type"),
           col("amount", "Amount", MONEY, True), col("balance", "Balance after", MONEY), col("notes", "Notes")],
          filters=("date", "branch", "customer"), sort="date", direction="desc")
def customer_ledger(actor, f):
    q = (db.select(CustomerLedgerEntry, Customer.name).join(Customer, Customer.id == CustomerLedgerEntry.customer_id)
         .where(*_between(CustomerLedgerEntry.created_at, f)).order_by(CustomerLedgerEntry.id.desc()))
    if f.customer_id:
        q = q.where(CustomerLedgerEntry.customer_id == f.customer_id)
    q = _bf(q, CustomerLedgerEntry.branch_id, actor, f.branch_id)
    return [{"date": e.created_at, "customer": n, "type": e.entry_type, "amount": money(e.amount),
             "balance": money(e.new_balance), "notes": e.notes or ""} for e, n in db.session.execute(q)]


@register("loyalty", "Loyalty", "Customers", "Points earned, redeemed and adjusted.",
          [col("date", "When", DATETIME), col("customer", "Customer"), col("type", "Type"),
           col("points", "Points", INT, True), col("balance", "Balance after", INT), col("notes", "Notes")],
          filters=("date", "branch", "customer"), sort="date", direction="desc")
def loyalty(actor, f):
    q = (db.select(LoyaltyTransaction, Customer.name).join(Customer, Customer.id == LoyaltyTransaction.customer_id)
         .where(*_between(LoyaltyTransaction.created_at, f)).order_by(LoyaltyTransaction.id.desc()))
    if f.customer_id:
        q = q.where(LoyaltyTransaction.customer_id == f.customer_id)
    q = _bf(q, LoyaltyTransaction.branch_id, actor, f.branch_id)
    return [{"date": t.created_at, "customer": n, "type": t.entry_type, "points": t.points,
             "balance": t.balance_after, "notes": t.notes or ""} for t, n in db.session.execute(q)]


@register("profit_and_loss", "Profit and loss statement", "Finance",
          "The one-page P&L for the period: sales, cost, expenses and profit.",
          [col("line", "Line"), col("amount", "Amount", MONEY), col("pct", "% of net sales", PCT)],
          permission="reports.financial")
def profit_and_loss_statement(actor, f):
    pl = _r.profit_and_loss(actor, branch_id=f.branch_id, date_from=f.date_from, date_to=f.date_to)
    net = pl["net_sales"]
    rows = [("Gross sales (billed)", pl["gross_sales"], None), ("Less: refunds", -pl["refunds"], None),
            ("Net sales", pl["net_sales"], D("100.00") if net > 0 else None),
            ("Less: cost of goods sold", -pl["cogs"], _pct(pl["cogs"], net) if net > 0 else None),
            ("Gross profit", pl["gross_profit"], pl["gross_margin_pct"] if net > 0 else None),
            ("Less: operating expenses", -pl["expenses"], _pct(pl["expenses"], net) if net > 0 else None),
            ("Net profit", pl["net_profit"], pl["net_margin_pct"] if net > 0 else None),
            ("Memo: discounts already deducted", pl["discounts"], None),
            ("Memo: tax collected (not income)", pl["tax"], None)]
    return [{"line": a, "amount": money(b), "pct": c} for a, b, c in rows]


@register("closing_summary", "Closing summary", "Finance",
          "Sales, payment methods, cash registers and wastage for a day or a range of days.",
          [col("section", "Section"), col("item", "Item"), col("amount", "Amount", MONEY), col("note", "Detail")])
def closing_summary(actor, f):
    data = _r.closing_range(actor, branch_id=f.branch_id, date_from=f.date_from, date_to=f.date_to)
    pl = data["pl"]
    rows = [{"section": "Summary", "item": "Net sales", "amount": pl["net_sales"], "note": f"{pl['order_count']} orders"},
            {"section": "Summary", "item": "Cost of goods sold", "amount": pl["cogs"], "note": ""},
            {"section": "Summary", "item": "Gross profit", "amount": pl["gross_profit"], "note": ""},
            {"section": "Summary", "item": "Wastage cost", "amount": data["wastage_cost"], "note": ""}]
    rows += [{"section": "Payments", "item": m.replace("_", " ").capitalize(), "amount": money(a or 0), "note": ""}
             for m, a in data["payment_methods"]]
    for s in data["cash_sessions"]:
        counted = f"counted {money(s.counted_cash)}" if s.counted_cash is not None else "still open"
        expected = f", expected {money(s.expected_cash)}" if s.expected_cash is not None else ""
        rows.append({"section": "Cash register", "item": s.location.name,
                     "amount": money(s.variance) if s.variance is not None else None,
                     "note": f"{s.status}: float {money(s.opening_float)}{expected}, {counted} (amount = variance)"})
    return rows


_SALES_FILTERS = ("employee", "order_type", "method")
for _k in ("sales_day", "sales_week", "sales_month", "sales_year", "sales_by_product", "sales_by_category",
           "sales_by_branch", "sales_by_employee", "sales_by_order_type", "sales_by_payment_method", "discounts",
           "refunds", "revenue", "tax", "gross_margin", "food_cost"):
    REGISTRY[_k].filters = tuple(dict.fromkeys((*REGISTRY[_k].filters, *_SALES_FILTERS)))
for _k in ("stock_movements", "wastage", "stock_adjustments", "stock_transfers", "expenses", "employees",
           "attendance", "shifts"):
    REGISTRY[_k].filters = tuple(dict.fromkeys((*REGISTRY[_k].filters, "employee")))


# ============================================================================== running ===========

def _sort_key(value):
    return (value is None, value if not isinstance(value, str) else value.lower())


def run(defn: ReportDef, actor, f: Filters, sort: str | None = None, direction: str | None = None):
    """Run a report; filter by the free-text search, sort, and compute column totals."""
    rows = defn.fn(actor, f)
    if f.q:
        needle = f.q.lower()
        text_keys = [c["key"] for c in defn.columns if c["kind"] == TEXT]
        rows = [r for r in rows if any(needle in str(r.get(k, "")).lower() for k in text_keys)]
    sort = sort if sort in {c["key"] for c in defn.columns} else defn.default_sort
    direction = direction if direction in ("asc", "desc") else defn.default_dir
    if sort:
        present = [r for r in rows if r.get(sort) is not None]
        missing = [r for r in rows if r.get(sort) is None]
        present.sort(key=lambda r: _sort_key(r[sort]), reverse=(direction == "desc"))
        rows = present + missing
    totals = {}
    for c in defn.columns:
        if c["total"]:
            totals[c["key"]] = sum((D(r[c["key"]]) for r in rows if r.get(c["key"]) is not None), D(0))
            if c["kind"] == MONEY:
                totals[c["key"]] = money(totals[c["key"]])
    return rows, totals, sort, direction


def visible_reports(actor):
    return [d for d in REGISTRY.values() if actor.has_permission(d.permission)]
