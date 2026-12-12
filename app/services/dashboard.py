"""
Dashboard figures. Everything is a live database query scoped to the branches the user may see
(and optionally one chosen branch). "Live state" cards (active tables, pending orders, low
stock...) ignore the date range; "period" cards (sales, expenses, profit...) use it.
"""
from __future__ import annotations

import datetime as dt

from app.core.authz import allowed_branch_ids
from app.core.money import D, money
from app.extensions import db
from app.models.expenses import Expense
from app.models.inventory import InventoryItem, Location, StockBalance, StockBatch
from app.models.kitchen import KitchenTicket
from app.models.pos import (
    CashRegisterSession,
    CustomerLedgerEntry,
    Invoice,
    Order,
    OrderLine,
    Refund,
    RefundLine,
    Reservation,
    Table,
)
from app.models.purchasing import PurchaseInvoice, SupplierLedgerEntry
from app.services import cash as cash_svc
from app.services import reporting
from app.services import settings as settings_svc

_bf = reporting._branch_filter


def daily_series(actor, *, branch_id=None, date_from, date_to, invoice_conds=(),
                 include_expenses=True) -> list[dict]:
    """One row per calendar day in the range: revenue, cogs, expenses, profit (all net of refunds)."""
    days = {}
    d = date_from
    while d <= date_to:
        days[d] = {"date": d, "gross_sales": D(0), "refunds": D(0), "cogs": D(0),
                   "restocked": D(0), "expenses": D(0)}
        d += dt.timedelta(days=1)

    day = db.func.date(Invoice.created_at)
    ref_conds = reporting.refund_invoice_condition(invoice_conds)
    q = _bf(db.select(day, db.func.sum(Invoice.total), db.func.sum(Invoice.cogs_total))
            .where(day >= date_from, day <= date_to, *invoice_conds).group_by(day),
            Invoice.branch_id, actor, branch_id)
    for d, total, cogs in db.session.execute(q):
        days[d]["gross_sales"], days[d]["cogs"] = D(total or 0), D(cogs or 0)

    rday = db.func.date(Refund.created_at)
    q = _bf(db.select(rday, db.func.sum(Refund.total_amount))
            .where(rday >= date_from, rday <= date_to, *ref_conds)
            .group_by(rday), Refund.branch_id, actor, branch_id)
    for d, total in db.session.execute(q):
        days[d]["refunds"] = D(total or 0)

    q = _bf(db.select(rday, db.func.sum(RefundLine.restocked_cost)).join(Refund)
            .where(rday >= date_from, rday <= date_to, *ref_conds).group_by(rday),
            Refund.branch_id, actor, branch_id)
    for d, total in db.session.execute(q):
        days[d]["restocked"] = D(total or 0)

    if include_expenses:
        q = _bf(db.select(Expense.expense_date, db.func.sum(Expense.amount))
                .where(Expense.expense_date >= date_from, Expense.expense_date <= date_to)
                .group_by(Expense.expense_date), Expense.branch_id, actor, branch_id)
        for d, total in db.session.execute(q):
            days[d]["expenses"] = D(total or 0)

    out = []
    for d in sorted(days):
        r = days[d]
        net_sales = money(r["gross_sales"] - r["refunds"])
        cogs = money(r["cogs"] - r["restocked"])
        gross = money(net_sales - cogs)
        out.append({"date": d, "gross_sales": money(r["gross_sales"]), "refunds": money(r["refunds"]),
                    "net_sales": net_sales, "cogs": cogs, "gross_profit": gross,
                    "gross_margin_pct": money(gross / net_sales * 100) if net_sales > 0 else D("0.00"),
                    "expenses": money(r["expenses"]), "net_profit": money(gross - r["expenses"])})
    return out


def _count(stmt):
    return db.session.scalar(stmt) or 0


def live_state(actor, branch_id=None) -> dict:
    today = dt.date.today()
    warn_days = int(settings_svc.get("inventory.expiry_warning_days"))

    active_tables = _count(_bf(db.select(db.func.count(Table.id)).where(
        Table.is_active.is_(True), Table.status == "occupied"), Table.branch_id, actor, branch_id))
    pending_orders = _count(_bf(db.select(db.func.count(Order.id)).where(Order.status == "open"),
                                Order.branch_id, actor, branch_id))
    kitchen_orders = _count(_bf(db.select(db.func.count(KitchenTicket.id)).where(
        KitchenTicket.status.in_(("queued", "preparing"))), KitchenTicket.branch_id, actor, branch_id))
    reservations = _count(_bf(db.select(db.func.count(Reservation.id)).where(
        db.func.date(Reservation.reserved_at) == today,
        Reservation.status.in_(("requested", "confirmed"))), Reservation.branch_id, actor, branch_id))

    stock = (db.select(db.func.count()).select_from(StockBalance).join(InventoryItem)
             .join(Location, Location.id == StockBalance.location_id)
             .where(InventoryItem.is_active.is_(True)))
    low = _count(_bf(stock.where(StockBalance.qty > 0, InventoryItem.reorder_level > 0,
                                 StockBalance.qty <= InventoryItem.reorder_level),
                     Location.branch_id, actor, branch_id))
    out = _count(_bf(stock.where(StockBalance.qty <= 0), Location.branch_id, actor, branch_id))

    batches = (db.select(db.func.count()).select_from(StockBatch)
               .join(Location, Location.id == StockBatch.location_id)
               .where(StockBatch.qty_remaining > 0, StockBatch.expiry_date.isnot(None)))
    expiring = _count(_bf(batches.where(StockBatch.expiry_date >= today,
                                        StockBatch.expiry_date <= today + dt.timedelta(days=warn_days)),
                          Location.branch_id, actor, branch_id))
    expired = _count(_bf(batches.where(StockBatch.expiry_date < today), Location.branch_id, actor, branch_id))

    sessions = db.session.scalars(_bf(
        db.select(CashRegisterSession).where(CashRegisterSession.status == "open"),
        CashRegisterSession.branch_id, actor, branch_id)).all()
    cash_balance = money(sum((cash_svc.session_cash_total(s.id) for s in sessions), D(0)))

    cust = _bf(db.select(db.func.coalesce(db.func.sum(CustomerLedgerEntry.amount), 0)),
               CustomerLedgerEntry.branch_id, actor, branch_id)
    sup = _bf(db.select(db.func.coalesce(db.func.sum(SupplierLedgerEntry.amount), 0)),
              SupplierLedgerEntry.branch_id, actor, branch_id)
    from app.models.qr import QrOrder, TableCall
    qr_pending = _count(_bf(db.select(db.func.count(QrOrder.id)).where(QrOrder.status == "pending"),
                            QrOrder.branch_id, actor, branch_id))
    table_calls = _count(_bf(db.select(db.func.count(TableCall.id)).where(TableCall.status == "open"),
                             TableCall.branch_id, actor, branch_id))
    return {"qr_pending": qr_pending, "table_calls": table_calls, "active_tables": active_tables,
            "pending_orders": pending_orders,
            "kitchen_orders": kitchen_orders, "reservations_today": reservations,
            "low_stock": low, "out_of_stock": out, "expiring": expiring, "expired": expired,
            "open_registers": len(sessions), "cash_balance": cash_balance,
            "customer_outstanding": money(db.session.scalar(cust) or 0),
            "supplier_outstanding": money(db.session.scalar(sup) or 0)}


def top_products(actor, *, branch_id=None, date_from, date_to, limit=5, invoice_conds=(),
                 category_id=None, item_id=None) -> list[dict]:
    day = db.func.date(Invoice.created_at)
    q = (db.select(InventoryItem.name, db.func.sum(OrderLine.quantity),
                   db.func.sum(OrderLine.final_net_amount))
         .join(OrderLine, OrderLine.item_id == InventoryItem.id)
         .join(Order, Order.id == OrderLine.order_id).join(Invoice, Invoice.order_id == Order.id)
         .where(day >= date_from, day <= date_to, *invoice_conds)
         .group_by(InventoryItem.name).order_by(db.func.sum(OrderLine.final_net_amount).desc())
         .limit(limit))
    if category_id:
        q = q.where(InventoryItem.category_id == category_id)
    if item_id:
        q = q.where(InventoryItem.id == item_id)
    q = _bf(q, Order.branch_id, actor, branch_id)
    return [{"name": n, "qty": D(qty or 0), "net": money(net or 0)} for n, qty, net in db.session.execute(q)]


def purchase_total(actor, *, branch_id=None, date_from, date_to):
    q = _bf(db.select(db.func.coalesce(db.func.sum(PurchaseInvoice.total), 0)).where(
        PurchaseInvoice.invoice_date >= date_from, PurchaseInvoice.invoice_date <= date_to),
        PurchaseInvoice.branch_id, actor, branch_id)
    return money(db.session.scalar(q) or 0)


def _product_invoice_condition(category_id, item_id):
    """Invoices that contain at least one line for the chosen product/category."""
    if not (category_id or item_id):
        return []
    lines = (db.select(OrderLine.order_id).join(InventoryItem, InventoryItem.id == OrderLine.item_id))
    if category_id:
        lines = lines.where(InventoryItem.category_id == category_id)
    if item_id:
        lines = lines.where(InventoryItem.id == item_id)
    return [Invoice.order_id.in_(lines)]


def _line_filters(category_id, item_id):
    conds = []
    if category_id:
        conds.append(InventoryItem.category_id == category_id)
    if item_id:
        conds.append(InventoryItem.id == item_id)
    return conds


def line_kpis(actor, *, branch_id=None, date_from, date_to, invoice_conds=(), category_id=None,
              item_id=None) -> dict:
    """Sales figures for just the chosen product/category, from the order lines themselves.

    Amounts are net of discounts and EXCLUDE tax, because tax is stored per line. Expenses and
    net profit are business-wide numbers with no product, so they are reported as None here.
    """
    day = db.func.date(Invoice.created_at)
    lf = _line_filters(category_id, item_id)
    q = _bf(db.select(db.func.coalesce(db.func.sum(OrderLine.final_net_amount), 0),
                      db.func.coalesce(db.func.sum(OrderLine.cogs_amount), 0),
                      db.func.coalesce(db.func.sum(OrderLine.final_tax_amount), 0),
                      db.func.count(db.distinct(Invoice.id)))
            .select_from(OrderLine).join(InventoryItem, InventoryItem.id == OrderLine.item_id)
            .join(Order, Order.id == OrderLine.order_id).join(Invoice, Invoice.order_id == Order.id)
            .where(day >= date_from, day <= date_to, *invoice_conds, *lf), Order.branch_id, actor, branch_id)
    net, cogs, tax, orders = db.session.execute(q).one()

    rday = db.func.date(Refund.created_at)
    rcond = reporting.refund_invoice_condition(invoice_conds)
    rq = _bf(db.select(db.func.coalesce(db.func.sum(RefundLine.net_amount), 0),
                       db.func.coalesce(db.func.sum(RefundLine.restocked_cost), 0))
             .select_from(RefundLine).join(Refund, Refund.id == RefundLine.refund_id)
             .join(OrderLine, OrderLine.id == RefundLine.order_line_id)
             .join(InventoryItem, InventoryItem.id == OrderLine.item_id)
             .where(rday >= date_from, rday <= date_to, *rcond, *lf), Refund.branch_id, actor, branch_id)
    refunded, restocked = db.session.execute(rq).one()

    gross_sales, refunds = money(net), money(refunded)
    net_sales = money(gross_sales - refunds)
    net_cogs = money(D(cogs) - D(restocked))
    gross_profit = money(net_sales - net_cogs)
    return {"gross_sales": gross_sales, "refunds": refunds, "net_sales": net_sales, "discounts": D("0.00"),
            "tax": money(tax), "cogs": net_cogs, "gross_profit": gross_profit,
            "gross_margin_pct": money(gross_profit / net_sales * 100) if net_sales > 0 else D("0.00"),
            "expenses": None, "net_profit": None, "net_margin_pct": None, "order_count": orders or 0}


def _line_daily_series(actor, *, branch_id, date_from, date_to, invoice_conds, category_id, item_id):
    day = db.func.date(Invoice.created_at)
    q = _bf(db.select(day, db.func.sum(OrderLine.final_net_amount)).select_from(OrderLine)
            .join(InventoryItem, InventoryItem.id == OrderLine.item_id)
            .join(Order, Order.id == OrderLine.order_id).join(Invoice, Invoice.order_id == Order.id)
            .where(day >= date_from, day <= date_to, *invoice_conds, *_line_filters(category_id, item_id))
            .group_by(day), Order.branch_id, actor, branch_id)
    totals = {d: money(t or 0) for d, t in db.session.execute(q)}
    out, d = [], date_from
    while d <= date_to:
        n = totals.get(d, D("0.00"))
        out.append({"date": d, "gross_sales": n, "refunds": D("0.00"), "net_sales": n, "cogs": D("0.00"),
                    "gross_profit": D("0.00"), "gross_margin_pct": D("0.00"), "expenses": D("0.00"),
                    "net_profit": D("0.00")})
        d += dt.timedelta(days=1)
    return out


def build(actor, *, branch_id=None, date_from=None, date_to=None, include_financial=True,
          category_id=None, item_id=None, user_id=None, order_type="", method="") -> dict:
    """All dashboard figures for the chosen period and filters.

    The filters (category, product, employee, order type, payment method) apply to the SALES side:
    sales, orders, cost, trend, top products and payment methods. Expenses, purchases and net profit
    belong to the whole business, so while a sales filter is active they are shown as "not
    applicable" rather than silently mixing a filtered number with an unfiltered one.
    """
    today = dt.date.today()
    date_from, date_to = date_from or today, date_to or today
    if branch_id is not None:
        ids = allowed_branch_ids(actor)
        if ids is not None and branch_id not in ids:
            branch_id = None
    conds = reporting.invoice_conditions(user_id, order_type, method)
    product_filtered = bool(category_id or item_id)
    sales_filtered = bool(conds) or product_filtered

    if product_filtered:
        pl = line_kpis(actor, branch_id=branch_id, date_from=date_from, date_to=date_to,
                       invoice_conds=conds, category_id=category_id, item_id=item_id)
    else:
        pl = reporting.profit_and_loss(actor, branch_id=branch_id, date_from=date_from, date_to=date_to,
                                       invoice_conds=conds)
        if sales_filtered:
            pl["expenses"] = pl["net_profit"] = pl["net_margin_pct"] = None
    pl["food_cost_pct"] = (money(pl["cogs"] / pl["net_sales"] * 100) if pl["net_sales"] > 0 else D("0.00"))

    trend_from = max(date_from, date_to - dt.timedelta(days=30))  # chart at most 31 days
    if product_filtered:
        series = _line_daily_series(actor, branch_id=branch_id, date_from=trend_from, date_to=date_to,
                                    invoice_conds=conds, category_id=category_id, item_id=item_id)
    else:
        series = daily_series(actor, branch_id=branch_id, date_from=trend_from, date_to=date_to,
                              invoice_conds=conds, include_expenses=not sales_filtered)
    peak = max([abs(r["net_sales"]) for r in series] + [abs(r["net_profit"]) for r in series]
               + [r["expenses"] for r in series] + [D(1)])
    for r in series:
        r["sales_h"] = int(abs(r["net_sales"]) / peak * 100)
        r["profit_h"] = int(abs(r["net_profit"]) / peak * 100)
        r["expense_h"] = int(r["expenses"] / peak * 100)

    pay_conds = [*conds, *_product_invoice_condition(category_id, item_id)]
    return {"pl": pl, "live": live_state(actor, branch_id), "series": series,
            "top_products": top_products(actor, branch_id=branch_id, date_from=date_from, date_to=date_to,
                                         invoice_conds=conds, category_id=category_id, item_id=item_id),
            "payment_methods": reporting.payment_method_breakdown(
                actor, branch_id=branch_id, date_from=date_from, date_to=date_to, invoice_conds=pay_conds),
            "purchases": None if sales_filtered else purchase_total(
                actor, branch_id=branch_id, date_from=date_from, date_to=date_to),
            "date_from": date_from, "date_to": date_to, "branch_id": branch_id,
            "include_financial": include_financial, "sales_filtered": sales_filtered,
            "product_filtered": product_filtered}
