"""The report registry: every report runs, key reports reconcile to the underlying transactions,
exports are valid files, and permissions / branch scoping hold."""
import datetime as dt
import io
from decimal import Decimal

from app.core.money import D
from app.extensions import db
from app.models.pos import Invoice
from app.services import inventory as inv_svc
from app.services import report_defs as defs
from app.services import report_export as export
from app.services import reporting
from tests.helpers import login, make_role, make_user
from tests.report_seed import actor, seed_activity


def _run(app, key, **kw):
    f = defs.Filters(**kw)
    return defs.run(defs.REGISTRY[key], actor(app), f)


def test_registry_covers_every_report_the_spec_lists():
    wanted = {"sales_day", "sales_week", "sales_month", "sales_year", "sales_by_product", "sales_by_category",
              "sales_by_branch", "sales_by_employee", "sales_by_order_type", "sales_by_payment_method",
              "discounts", "refunds", "purchase_returns", "revenue", "profit", "gross_margin", "food_cost",
              "current_stock", "stock_valuation", "stock_movements", "low_stock", "expiry", "batches",
              "wastage", "stock_adjustments", "stock_transfers", "purchases", "supplier_purchases",
              "expenses", "employees", "attendance", "customers", "customer_ledger", "suppliers",
              "supplier_ledger", "tax", "cash_register", "shifts", "loyalty"}
    assert wanted <= set(defs.REGISTRY), wanted - set(defs.REGISTRY)
    for d in defs.REGISTRY.values():  # every column's key must be unique, every kind known
        keys = [c["key"] for c in d.columns]
        assert len(keys) == len(set(keys)), d.key
        assert all(c["kind"] in (defs.TEXT, defs.MONEY, defs.QTY, defs.INT, defs.PCT, defs.DATE, defs.DATETIME)
                   for c in d.columns)


def test_every_report_runs_and_returns_only_its_declared_columns(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        a = actor(app)
        for key, d in defs.REGISTRY.items():
            rows, totals, _, _ = defs.run(d, a, defs.Filters(date_from=dt.date.today() - dt.timedelta(days=2)))
            declared = {c["key"] for c in d.columns}
            for r in rows:
                assert declared <= set(r), f"{key} missing {declared - set(r)}"
            assert set(totals) <= declared


def test_reports_with_seeded_data_are_not_empty(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        for key in ("sales_day", "sales_by_product", "sales_by_category", "sales_by_branch",
                    "sales_by_employee", "sales_by_order_type", "sales_by_payment_method", "refunds",
                    "profit", "revenue", "tax", "expenses", "current_stock", "stock_valuation",
                    "stock_movements", "wastage", "batches", "expiry", "purchases", "supplier_purchases",
                    "suppliers", "supplier_ledger", "customers", "customer_ledger", "loyalty",
                    "employees", "attendance", "shifts", "cash_register", "gross_margin", "food_cost"):
            rows, *_ = _run(app, key, date_from=dt.date.today() - dt.timedelta(days=1))
            assert rows, f"{key} returned nothing"


def test_sales_reports_reconcile_to_invoices_and_the_pl(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        today = dt.date.today()
        pl = reporting.profit_and_loss(actor(app), branch_id=ids["A"], date_from=today, date_to=today)
        kw = {"date_from": today, "date_to": today, "branch_id": ids["A"]}
        for key in ("sales_day", "sales_week", "sales_month", "sales_year"):
            rows, totals, *_ = _run(app, key, **kw)
            assert totals["gross_sales"] == pl["gross_sales"] == D("26.97"), key
            assert totals["refunds"] == pl["refunds"] == D("8.99"), key
            assert totals["net_sales"] == pl["net_sales"] == D("17.98"), key
        rows, totals, *_ = _run(app, "sales_by_product", **kw)
        invoices = db.session.scalars(db.select(Invoice)).all()
        assert totals["net_sales"] == sum(D(i.subtotal) - D(i.discount_total) for i in invoices) == D("26.97")
        assert rows[0]["name"] == "Classic Burger" and rows[0]["qty"] == D("3")
        assert totals["cogs"] == sum(D(i.cogs_total) for i in invoices) == D("3.60")
        rows, totals, *_ = _run(app, "sales_by_payment_method", **kw)
        assert {r["method"]: r["amount"] for r in rows} == {"Card": D("20.98")}  # 17.98 + 3.00
        rows, totals, *_ = _run(app, "sales_by_order_type", **kw)
        assert rows[0]["orders"] == 2 and rows[0]["total"] == D("26.97")


def test_profit_report_reconciles_to_the_pl(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        today = dt.date.today()
        pl = reporting.profit_and_loss(actor(app), branch_id=ids["A"], date_from=today, date_to=today)
        rows, totals, *_ = _run(app, "profit", date_from=today, date_to=today, branch_id=ids["A"])
        assert totals["net_sales"] == pl["net_sales"] and totals["cogs"] == pl["cogs"]
        assert totals["gross_profit"] == pl["gross_profit"] and totals["net_profit"] == pl["net_profit"]
        assert totals["expenses"] == pl["expenses"] == D("5.00")


def test_inventory_reports_reconcile_to_the_stock_ledger(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        rows, totals, *_ = _run(app, "stock_valuation", branch_id=ids["A"])
        assert totals["value"] == inv_svc.stock_valuation(x["loc_a"])
        rows, *_ = _run(app, "current_stock", branch_id=ids["A"])
        beef = next(r for r in rows if r["sku"] == "BEEF")
        assert beef["qty"] == inv_svc.current_balance(x["beef"], x["loc_a"])
        rows, totals, *_ = _run(app, "wastage", date_from=dt.date.today(), branch_id=ids["A"])
        assert rows[0]["qty"] == D("100") and rows[0]["value"] == D("0.80")  # FIFO: oldest, cheapest batch
        rows, *_ = _run(app, "expiry", branch_id=ids["A"])
        assert rows[0]["status"] == "Expiring soon" and rows[0]["days_left"] == 3


def test_money_and_ledger_reports_reconcile(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        today = dt.date.today()
        rows, totals, *_ = _run(app, "customers", date_from=today)
        joe = next(r for r in rows if r["name"] == "Regular Joe")
        assert joe["owed"] == D("5.99") and joe["spent"] == D("8.99") and joe["points"] == 8
        rows, *_ = _run(app, "suppliers", date_from=today)
        assert rows[0]["owed"] == D("5.00") and rows[0]["purchases"] == D("5.00")
        rows, totals, *_ = _run(app, "tax", date_from=today)
        assert totals["collected"] == D("0.00")
        rows, *_ = _run(app, "cash_register", date_from=today)
        assert rows[0]["float"] == D("50.00") and rows[0]["status"] == "open"


def test_search_and_sort(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        a = actor(app)
        d = defs.REGISTRY["stock_movements"]
        rows, *_ = defs.run(d, a, defs.Filters(q="beef"))
        assert rows and all("beef" in r["item"].lower() for r in rows)
        rows, *_ = defs.run(d, a, defs.Filters(q="no-such-thing"))
        assert rows == []
        asc, *_ = defs.run(d, a, defs.Filters(), "qty", "asc")
        desc, *_ = defs.run(d, a, defs.Filters(), "qty", "desc")
        assert [r["qty"] for r in asc] == sorted(r["qty"] for r in asc)
        assert [r["qty"] for r in desc] == sorted((r["qty"] for r in desc), reverse=True)
        junk, *_ = defs.run(d, a, defs.Filters(), "; drop table", "sideways")  # ignored, not an error
        assert len(junk) == len(asc)


def test_exports_are_valid_files_with_real_numbers(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
        d = defs.REGISTRY["sales_by_product"]
        rows, totals, *_ = defs.run(d, actor(app), defs.Filters())
        csv_bytes = export.to_csv(d, rows, totals)
        assert csv_bytes.startswith(b"\xef\xbb\xbf") and b"Classic Burger" in csv_bytes and b"Total" in csv_bytes
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(export.to_xlsx(d, rows, totals, "test"))).active
        assert ws["A4"].value == "Product"
        net_col = [c["key"] for c in d.columns].index("net_sales") + 1
        assert float(ws.cell(row=5, column=net_col).value) == 26.97          # a number, not text
        assert float(ws.cell(row=ws.max_row, column=net_col).value) == 26.97  # totals row
        assert export.to_pdf(d, rows, totals, "test").startswith(b"%PDF")
        assert export.to_pdf(d, [], {}, "empty").startswith(b"%PDF")          # empty report still renders


def test_export_neutralises_spreadsheet_formulas():
    d = defs.ReportDef("t", "T", "g", "", [defs.col("name", "Name")], lambda a, f: [])
    out = export.to_csv(d, [{"name": "=HYPERLINK(\"http://evil\")"}, {"name": "-1+1"}], {})
    assert b"'=HYPERLINK" in out and b"'-1+1" in out


def test_reports_over_http_render_filter_paginate_and_export(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
    make_user(app, "boss", "Owner", all_branches=True)
    c = login(app, "boss")
    assert "Sales by product" in c.get("/reports/").get_data(as_text=True)
    for key in defs.REGISTRY:
        r = c.get(f"/reports/{key}")
        assert r.status_code == 200, key
        assert "{{" not in r.get_data(as_text=True), key
    for url in ("/reports/sales_day?from=garbage&to=", "/reports/sales_day?sort=%3Bdrop&dir=up",
                "/reports/sales_day?page=999", "/reports/sales_day?branch_id=abc", "/reports/expiry?status=expired"):
        assert c.get(url).status_code == 200, url
    for fmt, mime, magic in (("csv", "text/csv", b"\xef\xbb\xbf"), ("xlsx", "spreadsheetml", b"PK"),
                             ("pdf", "application/pdf", b"%PDF")):
        r = c.get(f"/reports/sales_by_product?format={fmt}")
        assert r.status_code == 200 and mime in r.content_type and r.data.startswith(magic), fmt
        assert "attachment" in r.headers["Content-Disposition"]
    assert c.get("/reports/sales_by_product?format=exe").status_code == 404
    assert c.get("/reports/not-a-report").status_code == 404
    html = c.get("/reports/stock_movements?q=beef").get_data(as_text=True)
    assert "Beef mince" in html


def test_pagination_splits_rows_and_shows_totals_on_the_last_page(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        from app.models.inventory import Location
        a = actor(app)
        loc = db.session.get(Location, x["loc_a"])
        beef = db.session.get(__import__("app.models.inventory", fromlist=["InventoryItem"]).InventoryItem, x["beef"])
        for _ in range(60):  # 60 ledger rows > the 50-row page size
            inv_svc.receive_stock(item=beef, location=loc, quantity="1", unit_cost="0.01", actor=a)
        db.session.commit()
    make_user(app, "boss", "Owner", all_branches=True)
    c = login(app, "boss")
    p1 = c.get("/reports/stock_movements").get_data(as_text=True)
    p2 = c.get("/reports/stock_movements?page=2").get_data(as_text=True)
    assert "page 1 of 2" in p1 and "<tfoot>" not in p1 and "<tfoot>" in p2 and "page 2 of 2" in p2


def test_financial_and_export_permissions_are_enforced_by_the_backend(finance):
    app, ids, x, p, f = finance
    make_role(app, "Ops", ["reports.view", "dashboard.view"])
    make_role(app, "Ops Export", ["reports.view", "reports.export", "dashboard.view"])
    make_user(app, "ops", "Ops", branches=[ids["A"]])
    make_user(app, "opsx", "Ops Export", branches=[ids["A"]])
    ops, opsx = login(app, "ops"), login(app, "opsx")
    for key in ("profit", "gross_margin", "food_cost", "stock_valuation", "revenue", "tax"):
        assert ops.get(f"/reports/{key}").status_code == 403, key
    assert ops.get("/reports/sales_day").status_code == 200
    assert ops.get("/reports/sales_day?format=csv").status_code == 403           # no reports.export
    assert opsx.get("/reports/sales_day?format=csv").status_code == 200
    assert opsx.get("/reports/profit?format=csv").status_code == 403             # export != financial
    index = ops.get("/reports/").get_data(as_text=True)
    assert "Sales by product" in index and "Gross margin" not in index and "Stock valuation" not in index
    make_user(app, "nobody", "Kitchen Staff", branches=[ids["A"]])
    assert login(app, "nobody").get("/reports/").status_code == 403


def test_reports_are_branch_scoped(finance):
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)  # all activity is in branch A: 26.97 billed
    make_user(app, "mgra", "Branch Manager", branches=[ids["A"]])
    make_user(app, "mgrb", "Branch Manager", branches=[ids["B"]])
    # the item filter dropdown lists the (global) catalogue, so assert on the sales FIGURE, not the name
    assert "26.97" in login(app, "mgra").get("/reports/sales_by_product").get_data(as_text=True)
    mgr_b = login(app, "mgrb")
    assert "26.97" not in mgr_b.get("/reports/sales_by_product").get_data(as_text=True)
    # explicitly asking for another branch's data must not leak it either
    assert "26.97" not in mgr_b.get(f"/reports/sales_by_product?branch_id={ids['A']}").get_data(as_text=True)
    with app.app_context():
        from app.models.auth import User
        b_user = db.session.scalar(db.select(User).where(User.username == "mgrb"))
        for key in ("sales_by_product", "sales_day", "refunds", "expenses", "customers", "customer_ledger",
                    "supplier_ledger", "attendance", "employees"):
            rows, totals, *_ = defs.run(defs.REGISTRY[key], b_user, defs.Filters(branch_id=ids["A"]))
            # Customers are a global record shared by every branch (like the customer page itself), so
            # their loyalty-points balance is not branch data; orders/spent/owed above ARE scoped.
            money_cols = [k for k, v in totals.items()
                          if isinstance(v, Decimal) and v != 0 and not (key == "customers" and k == "points")]
            assert not money_cols, f"{key} leaked {money_cols} to a branch B manager"


def test_explicit_branch_id_can_never_widen_access_on_the_summary_pages(finance):
    """Regression (security): _branch_filter used to honour ?branch_id= WITHOUT also restricting to the
    caller's branches, so a branch B user could read branch A's P&L, daily closing and employee sales."""
    app, ids, x, p, f = finance
    with app.app_context():
        seed_activity(app, ids, x, f)
    make_role(app, "Branch Finance", ["reports.view", "reports.financial", "dashboard.view"])
    make_user(app, "finb", "Branch Finance", branches=[ids["B"]])
    c = login(app, "finb")
    for url in (f"/reports/profit-and-loss?branch_id={ids['A']}", f"/reports/daily-closing?branch_id={ids['A']}",
                f"/reports/employee-sales?branch_id={ids['A']}", f"/?branch_id={ids['A']}"):
        html = c.get(url).get_data(as_text=True)
        assert c.get(url).status_code == 200, url
        assert "26.97" not in html and "17.98" not in html, f"{url} leaked branch A figures"
    with app.app_context():
        from app.models.auth import User
        b_user = db.session.scalar(db.select(User).where(User.username == "finb"))
        today = dt.date.today()
        pl = reporting.profit_and_loss(b_user, branch_id=ids["A"], date_from=today, date_to=today)
        assert pl["gross_sales"] == D("0.00") and pl["order_count"] == 0
        assert reporting.sales_by_employee(b_user, branch_id=ids["A"], date_from=today, date_to=today) == []
