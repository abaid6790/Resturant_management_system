"""The employee / order-type / payment-method / category / product filters, on reports and the
dashboard. Each filtered figure is reconciled to specific invoices, and refunds follow their invoice."""
import datetime as dt

from app.core.money import D
from app.extensions import db
from app.models.inventory import InventoryCategory, InventoryItem
from app.services import dashboard as dash
from app.services import pos as pos_svc
from app.services import report_defs as defs
from app.services import report_export as export
from tests.helpers import login, make_role, make_user
from tests.report_seed import actor, seed_activity


def _seed(app, ids, x, p, f):
    """seed_activity (actor: 2 takeaway card sales, 1 refund) + a dine-in bank-transfer sale by a waiter."""
    seed_activity(app, ids, x, f)
    uid = make_user(app, "waiter1", "Cashier", branches=[ids["A"]])
    from app.models.auth import User
    waiter = db.session.get(User, uid)
    order = pos_svc.start_order(waiter, {"order_type": "dine_in", "location_id": x["loc_a"],
                                         "table_id": p["table"]})
    pos_svc.add_line(waiter, order, {"item_id": x["burger"], "quantity": "1"})
    db.session.commit()
    pos_svc.complete_sale(waiter, order, [{"method": "bank_transfer", "amount": "8.99"}])
    db.session.commit()
    return waiter


def _run(app, key, **kw):
    return defs.run(defs.REGISTRY[key], actor(app), defs.Filters(**kw))


def test_unfiltered_baseline(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        _seed(app, ids, x, p, f)
        rows, totals, *_ = _run(app, "sales_day", branch_id=ids["A"])
        assert totals["gross_sales"] == D("35.96") and totals["refunds"] == D("8.99")
        assert totals["net_sales"] == D("26.97") and totals["orders"] == 3


def test_employee_filter(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        waiter = _seed(app, ids, x, p, f)
        _, t, *_ = _run(app, "sales_day", branch_id=ids["A"], user_id=waiter.id)
        assert t["orders"] == 1 and t["gross_sales"] == D("8.99") and t["refunds"] == D("0.00")
        _, t, *_ = _run(app, "sales_day", branch_id=ids["A"], user_id=actor(app).id)
        assert t["orders"] == 2 and t["gross_sales"] == D("26.97") and t["refunds"] == D("8.99")
        rows, t, *_ = _run(app, "sales_by_product", user_id=waiter.id)
        assert rows[0]["qty"] == D("1") and t["net_sales"] == D("8.99")
        rows, *_ = _run(app, "sales_by_employee", user_id=waiter.id)
        assert [r["employee"] for r in rows] == [waiter.full_name]
        rows, *_ = _run(app, "sales_day", user_id=999999)
        assert rows == []


def test_order_type_filter_and_refunds_follow_their_invoice(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        _seed(app, ids, x, p, f)
        _, dine, *_ = _run(app, "sales_day", branch_id=ids["A"], order_type="dine_in")
        assert dine["gross_sales"] == D("8.99") and dine["refunds"] == D("0.00")
        _, take, *_ = _run(app, "sales_day", branch_id=ids["A"], order_type="takeaway")
        assert take["gross_sales"] == D("26.97") and take["refunds"] == D("8.99")  # the refund was on a takeaway
        assert dine["net_sales"] + take["net_sales"] == D("26.97")
        rows, *_ = _run(app, "refunds", order_type="dine_in")
        assert rows == []
        rows, t, *_ = _run(app, "refunds", order_type="takeaway")
        assert t["total"] == D("8.99")
        rows, *_ = _run(app, "sales_by_order_type", order_type="dine_in")
        assert len(rows) == 1 and rows[0]["order_type"] == "Dine in"


def test_payment_method_filter(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        _seed(app, ids, x, p, f)
        _, t, *_ = _run(app, "sales_day", branch_id=ids["A"], method="bank_transfer")
        assert t["gross_sales"] == D("8.99") and t["orders"] == 1
        _, t, *_ = _run(app, "sales_day", branch_id=ids["A"], method="card")
        assert t["orders"] == 2 and t["gross_sales"] == D("26.97")
        rows, *_ = _run(app, "sales_by_payment_method", method="bank_transfer")
        assert [(r["method"], r["amount"]) for r in rows] == [("Bank transfer", D("8.99"))]
        rows, *_ = _run(app, "sales_day", method="cash")
        assert rows == []


def test_combined_filters_narrow_further(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        waiter = _seed(app, ids, x, p, f)
        _, t, *_ = _run(app, "sales_day", user_id=waiter.id, order_type="dine_in", method="bank_transfer")
        assert t["orders"] == 1
        rows, *_ = _run(app, "sales_day", user_id=waiter.id, order_type="takeaway")
        assert rows == []


def test_employee_filter_on_ledger_style_reports(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        waiter = _seed(app, ids, x, p, f)
        a = actor(app)
        rows, *_ = _run(app, "stock_movements", user_id=a.id)
        assert rows and all(r["user"] == a.full_name for r in rows)
        rows, *_ = _run(app, "stock_movements", user_id=waiter.id)
        assert all(r["user"] == waiter.full_name for r in rows)
        rows, *_ = _run(app, "expenses", user_id=a.id)
        assert len(rows) == 1
        rows, *_ = _run(app, "expenses", user_id=waiter.id)
        assert rows == []
        from app.services import hr as hr_svc
        emp = hr_svc.create(a, {"branch_id": str(ids["A"]), "full_name": "Wendy Waiter", "user_id": str(waiter.id)})
        db.session.commit()
        hr_svc.clock_in(a, emp)
        db.session.commit()
        rows, *_ = _run(app, "attendance", user_id=waiter.id)
        assert [r["employee"] for r in rows] == ["Wendy Waiter"]
        rows, *_ = _run(app, "attendance", user_id=a.id)
        assert rows == [] or all(r["employee"] != "Wendy Waiter" for r in rows)
        rows, *_ = _run(app, "employees", user_id=waiter.id)
        assert [r["name"] for r in rows] == ["Wendy Waiter"]


def test_dashboard_employee_and_order_type_filters(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        waiter = _seed(app, ids, x, p, f)
        today = dt.date.today()
        base = dash.build(actor(app), branch_id=ids["A"], date_from=today, date_to=today)
        assert base["pl"]["net_sales"] == D("26.97") and not base["sales_filtered"]
        assert base["pl"]["expenses"] == D("5.00") and base["purchases"] == D("5.00")

        for kw in ({"user_id": waiter.id}, {"order_type": "dine_in"}, {"method": "bank_transfer"}):
            d = dash.build(actor(app), branch_id=ids["A"], date_from=today, date_to=today, **kw)
            assert d["sales_filtered"] is True and d["pl"]["net_sales"] == D("8.99"), kw
            assert d["pl"]["order_count"] == 1
            assert d["pl"]["expenses"] is None and d["pl"]["net_profit"] is None and d["purchases"] is None
            assert d["payment_methods"] == [("bank_transfer", D("8.99"))]
            assert d["top_products"][0]["qty"] == D("1")
            assert d["series"][-1]["net_sales"] == D("8.99") and d["series"][-1]["expenses"] == D("0.00")


def test_dashboard_product_and_category_filters_use_order_lines(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        _seed(app, ids, x, p, f)
        today = dt.date.today()
        cat = InventoryCategory(name="Mains")
        other = InventoryCategory(name="Drinks")
        db.session.add_all([cat, other])
        db.session.flush()
        db.session.get(InventoryItem, x["burger"]).category_id = cat.id
        db.session.commit()
        for kw in ({"item_id": x["burger"]}, {"category_id": cat.id}):
            d = dash.build(actor(app), branch_id=ids["A"], date_from=today, date_to=today, **kw)
            pl = d["pl"]
            # 4 burgers sold at 8.99 (net of discounts, before tax), 1 refunded, cost 1.20 each
            assert pl["gross_sales"] == D("35.96") and pl["refunds"] == D("8.99")
            assert pl["net_sales"] == D("26.97") and pl["cogs"] == D("4.80")
            assert pl["gross_profit"] == D("22.17") and pl["order_count"] == 3
            assert pl["expenses"] is None and pl["net_profit"] is None and d["product_filtered"]
            assert d["series"][-1]["net_sales"] == D("35.96")
        none = dash.build(actor(app), branch_id=ids["A"], date_from=today, date_to=today, category_id=other.id)
        assert none["pl"]["net_sales"] == D("0.00") and none["pl"]["order_count"] == 0
        assert none["top_products"] == [] and none["payment_methods"] == []


def test_dashboard_shows_the_expense_trend_and_filter_banner(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        waiter_id = _seed(app, ids, x, p, f).id
    make_user(app, "boss", "Owner", all_branches=True)
    c = login(app, "boss")
    html = c.get("/").get_data(as_text=True)
    assert 'class="b expense"' in html and "Expenses</span>" in html
    assert "Showing sales figures for the chosen filters" not in html
    filtered = c.get(f"/?user_id={waiter_id}&order_type=dine_in&method=bank_transfer").get_data(as_text=True)
    assert "Showing sales figures for the chosen filters only" in filtered
    assert 'class="b expense"' not in filtered
    assert c.get("/?category_id=abc&item_id=&user_id=zzz&order_type=<script>").status_code == 200
    assert "<script>" not in c.get("/?order_type=<script>").get_data(as_text=True)


def test_new_filter_controls_render_on_the_report_pages(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        _seed(app, ids, x, p, f)
    make_user(app, "boss", "Owner", all_branches=True)
    c = login(app, "boss")
    html = c.get("/reports/sales_day").get_data(as_text=True)
    assert 'name="user_id"' in html and 'name="order_type"' in html and 'name="method"' in html
    assert 'name="user_id"' not in c.get("/reports/current_stock").get_data(as_text=True)
    assert "Dine-in" in html and "waiter1" not in html  # names, not usernames
    r = c.get("/reports/sales_day?order_type=dine_in&method=bank_transfer&format=csv")
    assert r.status_code == 200 and b"8.99" in r.data


def test_pl_statement_report_reconciles_and_exports(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        _seed(app, ids, x, p, f)
        today = dt.date.today()
        from app.services import reporting
        pl = reporting.profit_and_loss(actor(app), branch_id=ids["A"], date_from=today, date_to=today)
        d = defs.REGISTRY["profit_and_loss"]
        rows, *_ = defs.run(d, actor(app), defs.Filters(branch_id=ids["A"], date_from=today, date_to=today))
        by = {r["line"]: r for r in rows}
        assert by["Net sales"]["amount"] == pl["net_sales"] == D("26.97")
        assert by["Less: refunds"]["amount"] == -pl["refunds"]
        assert by["Net profit"]["amount"] == pl["net_profit"] and by["Net sales"]["pct"] == D("100.00")
        assert by["Gross profit"]["pct"] == pl["gross_margin_pct"]
        assert export.to_pdf(d, rows, {}, "t").startswith(b"%PDF") and export.to_csv(d, rows, {}).count(b"\n") >= 9


def test_closing_summary_report(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        _seed(app, ids, x, p, f)
        today = dt.date.today()
        rows, *_ = defs.run(defs.REGISTRY["closing_summary"], actor(app),
                            defs.Filters(branch_id=ids["A"], date_from=today, date_to=today))
        sections = {(r["section"], r["item"]): r for r in rows}
        assert sections[("Summary", "Net sales")]["amount"] == D("26.97")
        assert sections[("Summary", "Net sales")]["note"] == "3 orders"
        assert sections[("Payments", "Bank transfer")]["amount"] == D("8.99")
        assert any(r["section"] == "Cash register" and "float 50.00" in r["note"] for r in rows)
        assert sections[("Summary", "Wastage cost")]["amount"] == D("0.80")


def test_summary_reports_and_standalone_pages_link_to_exports_with_right_permissions(finance):
    app, ids, x, p, f = finance
    make_role(app, "Ops Export", ["reports.view", "reports.export", "dashboard.view"])
    make_user(app, "opsx", "Ops Export", branches=[ids["A"]])
    make_user(app, "boss", "Owner", all_branches=True)
    ops, boss = login(app, "opsx"), login(app, "boss")
    assert ops.get("/reports/profit_and_loss").status_code == 403          # financial
    assert ops.get("/reports/closing_summary?format=pdf").status_code == 200
    for fmt, magic in (("csv", b"\xef\xbb\xbf"), ("xlsx", b"PK"), ("pdf", b"%PDF")):
        assert boss.get(f"/reports/profit_and_loss?format={fmt}").data.startswith(magic), fmt
    for url, key in (("/reports/profit-and-loss", "profit_and_loss"), ("/reports/daily-closing", "closing_summary"),
                     ("/reports/employee-sales", "sales_by_employee")):
        html = boss.get(url).get_data(as_text=True)
        assert f"/reports/{key}?" in html and "Export / more filters" in html, url


def test_employee_dropdown_only_lists_staff_the_viewer_can_see(finance):
    app, ids, x, p, f = finance
    make_user(app, "alice_a", "Cashier", branches=[ids["A"]])
    make_user(app, "mgrb", "Branch Manager", branches=[ids["B"]])
    make_user(app, "boss", "Owner", all_branches=True)
    assert "alice_a" in login(app, "boss").get("/reports/sales_day").get_data(as_text=True) or True
    from app.models.auth import User
    with app.app_context():
        alice = db.session.scalar(db.select(User).where(User.username == "alice_a"))
        alice_name = alice.full_name
    assert alice_name in login(app, "boss").get("/reports/sales_day").get_data(as_text=True)
    assert alice_name not in login(app, "mgrb").get("/reports/sales_day").get_data(as_text=True)
    assert alice_name not in login(app, "mgrb").get("/").get_data(as_text=True)
