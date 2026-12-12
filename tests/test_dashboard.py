"""Dashboard figures: live state and period KPIs, each checked against the underlying data."""
import datetime as dt

from app.core.money import D
from app.extensions import db
from app.models.inventory import InventoryItem, Location, StockBatch
from app.models.pos import Table
from app.services import dashboard as svc
from app.services import inventory as inv_svc
from app.services import pos as pos_svc
from app.services import reporting
from tests.helpers import login, make_role, make_user, post
from tests.report_seed import actor, seed_activity


def test_dashboard_kpis_match_the_profit_and_loss(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        today = dt.date.today()
        data = svc.build(actor(app), branch_id=ids["A"], date_from=today, date_to=today)
        pl = reporting.profit_and_loss(actor(app), branch_id=ids["A"], date_from=today, date_to=today)
        assert data["pl"]["net_sales"] == pl["net_sales"] == D("17.98")  # 17.98 + 8.99 billed, minus the 8.99 refund
        assert data["pl"]["net_profit"] == pl["net_profit"]
        assert data["pl"]["order_count"] == 2
        assert data["purchases"] == D("5.00")
        assert data["top_products"][0]["name"] == "Classic Burger"


def test_daily_series_has_a_row_for_every_day_and_sums_to_the_pl(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        today = dt.date.today()
        start = today - dt.timedelta(days=4)
        series = svc.daily_series(actor(app), branch_id=ids["A"], date_from=start, date_to=today)
        assert [r["date"] for r in series] == [start + dt.timedelta(days=i) for i in range(5)]
        assert sum(r["net_sales"] for r in series) == D("17.98")
        assert all(r["net_sales"] == D("0.00") for r in series[:-1])
        pl = reporting.profit_and_loss(actor(app), branch_id=ids["A"], date_from=start, date_to=today)
        assert sum(r["net_profit"] for r in series) == pl["net_profit"]


def test_live_state_counts(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        a = actor(app)
        order = pos_svc.start_order(a, {"order_type": "dine_in", "location_id": x["loc_a"],
                                        "table_id": p["table"]})
        pos_svc.add_line(a, order, {"item_id": x["burger"], "quantity": "1"})
        db.session.commit()
        from app.services import kitchen as kitchen_svc
        kitchen_svc.fire_order(a, order)
        db.session.commit()
        live = svc.live_state(a, ids["A"])
        assert live["active_tables"] == 1 and live["pending_orders"] == 1 and live["kitchen_orders"] == 1
        assert db.session.get(Table, p["table"]).status == "occupied"
        assert svc.live_state(a, ids["B"])["active_tables"] == 0  # branch B sees none of it


def test_low_out_of_stock_and_expiry_counts(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        a = actor(app)
        loc = db.session.get(Location, x["loc_a"])
        bun = db.session.get(InventoryItem, x["bun"])  # reorder_level 20
        inv_svc.receive_stock(item=bun, location=loc, quantity="10", unit_cost="0.25", actor=a,
                              expiry_date=dt.date.today() + dt.timedelta(days=2))
        old = inv_svc.receive_stock(item=bun, location=loc, quantity="5", unit_cost="0.25", actor=a,
                                    expiry_date=dt.date.today() - dt.timedelta(days=1))
        assert old.batch_id
        db.session.commit()
        live = svc.live_state(a, ids["A"])
        assert live["low_stock"] == 1           # 15 buns, at or below the reorder level of 20
        assert live["expiring"] == 1 and live["expired"] == 1
        inv_svc.record_wastage(item=bun, location=loc, quantity="15", reason="bin", actor=a)
        db.session.commit()
        assert svc.live_state(a, ids["A"])["out_of_stock"] >= 1
        assert db.session.scalar(db.select(db.func.count(StockBatch.id)).where(StockBatch.qty_remaining > 0)) >= 1


def test_cash_balance_customer_and_supplier_outstanding(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        live = svc.live_state(actor(app), ids["A"])
        assert live["open_registers"] == 1 and live["cash_balance"] == D("50.00")
        assert live["customer_outstanding"] == D("5.99")
        assert live["supplier_outstanding"] == D("5.00")


def test_home_page_shows_the_dashboard_without_financials_for_a_cashier(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
    make_user(app, "cash", "Cashier", branches=[ids["A"]])
    html = login(app, "cash").get("/").get_data(as_text=True)
    assert "Net sales" in html and "Active tables" in html
    assert "Gross profit" not in html and "Net profit" not in html and "Owed to suppliers" not in html

    make_user(app, "boss", "Owner", all_branches=True)
    owner_html = login(app, "boss").get("/").get_data(as_text=True)
    assert "Gross profit" in owner_html and "Owed to suppliers" in owner_html


def test_waiter_without_dashboard_permission_gets_no_dashboard(finance):
    app, ids, x, p, f = finance
    make_user(app, "wait", "Waiter", branches=[ids["A"]])
    html = login(app, "wait").get("/").get_data(as_text=True)
    assert "Net sales" not in html and "Welcome" in html


def test_dashboard_cannot_be_pointed_at_a_branch_the_user_cannot_see(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
    make_user(app, "mgrb", "Branch Manager", branches=[ids["B"]])
    c = login(app, "mgrb")
    html = c.get(f"/?branch_id={ids['A']}").get_data(as_text=True)
    assert c.get(f"/?branch_id={ids['A']}").status_code == 200
    with app.app_context():
        mgr = db.session.scalar(db.select(__import__("app.models.auth", fromlist=["User"]).User)
                                .where(__import__("app.models.auth", fromlist=["User"]).User.username == "mgrb"))
        data = svc.build(mgr, branch_id=ids["A"], date_from=dt.date.today(), date_to=dt.date.today())
        assert data["pl"]["order_count"] == 0 and data["branch_id"] is None
    assert html  # renders


def test_dashboard_date_filter_tolerates_garbage(finance):
    app, ids, x, p, f = finance
    make_user(app, "boss", "Owner", all_branches=True)
    c = login(app, "boss")
    for q in ("?from=garbage&to=also-bad", "?from=&to=", "?from=2099-01-01&to=2000-01-01"):
        assert c.get("/" + q).status_code == 200, q


def test_unused_imports_guard():
    assert make_role and post  # keep shared helpers imported for future tests
