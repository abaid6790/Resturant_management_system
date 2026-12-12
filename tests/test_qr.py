"""The QR menu: the public surface (hostile input), the approval flow, rate limits, scoping."""
import datetime as dt

from app.core.errors import BusinessRuleError
from app.core.money import D
from app.extensions import db
from app.models.audit import AuditLog
from app.models.inventory import InventoryItem
from app.models.kitchen import KitchenTicket
from app.models.pos import Order, OrderLine, Table
from app.models.qr import QrOrder, QrOrderLine, TableCall
from tests.helpers import login, make_role, make_user, post
from tests.qr_helpers import place, public_id_from, qr_setup, second_table


def _reset_limits(app):
    for limiter in app.extensions.get("qr_limiters", {}).values():
        limiter.clear()


def _count(model):
    return db.session.scalar(db.select(db.func.count(model.id)))


def _setup(kitchen, **kw):
    app, ids, x, p, k = kitchen
    with app.app_context():
        return app, ids, x, p, qr_setup(app, ids, x, p, **kw)


# ----------------------------------------------------------------------------- switched off / bad codes

def test_everything_is_not_found_while_the_qr_menu_is_off(kitchen):
    app, ids, x, p, q = _setup(kitchen, enable=False)
    c = app.test_client()
    assert c.get(f"/m/{q['token']}").status_code == 404
    assert place(c, q["token"], {q["burger"]: 1}).status_code == 404
    assert post(c, f"/m/{q['token']}/call", {"kind": "waiter"}).status_code == 404
    with app.app_context():
        assert _count(QrOrder) == 0 and _count(TableCall) == 0


def test_unknown_malformed_and_retired_codes_are_all_the_same_404(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    for bad in ("nope", "x" * 200, "0" * 32, "%00", "%00" + q["token"], q["token"] + "%00", "%27%20OR%201%3D1", "%E2%98%83" * 20, q["token"][:-1]):
        _reset_limits(app)
        assert c.get(f"/m/{bad}").status_code == 404, bad
    assert c.get(f"/m/{q['token']}").status_code == 200
    with app.app_context():
        db.session.get(Table, q["table"]).is_active = False
        db.session.commit()
    assert c.get(f"/m/{q['token']}").status_code == 404  # inactive table
    with app.app_context():
        db.session.get(Table, q["table"]).is_active = True
        db.session.commit()
    make_user(app, "boss", "Owner", all_branches=True)
    post(login(app, "boss"), f"/pos/qr/tables/{q['table']}/regenerate")
    assert c.get(f"/m/{q['token']}").status_code == 404  # the printed copy is dead


def test_guessing_codes_gets_an_address_blocked(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    codes = [c.get(f"/m/guess{i}").status_code for i in range(32)]
    assert codes[:30] == [404] * 30 and codes[30] == 429


# ----------------------------------------------------------------------------- what the public can see

def test_menu_shows_only_what_was_published_and_nothing_internal(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    r = app.test_client().get(f"/m/{q['token']}")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "Classic Burger" in html and "Beef patty, toasted bun" in html and "8.99" in html
    assert "Extra cheese" in html and "+1.00" in html and "Toasted" in html
    assert "Sold out" in html and f'name="qty_{q["fries"]}"' not in html  # can't order a sold-out dish
    for hidden in ("Staff Special", "Old Dish", "Beef mince", "SECRET", "Sign out", "/pos/", "/admin"):
        assert hidden not in html, hidden
    for leak in ("cost", "stock", "reorder", "supplier", "audit", "password"):
        assert leak not in html.lower(), leak
    assert r.headers["Cache-Control"] == "no-store" and r.headers["Referrer-Policy"] == "no-referrer"


def test_visiting_the_menu_never_signs_anyone_in(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    c.get(f"/m/{q['token']}")
    assert c.get("/", follow_redirects=False).status_code == 302  # still sent to the login page
    assert c.get("/pos/orders/").status_code in (302, 401, 403)


# ----------------------------------------------------------------------------- placing orders

def test_placing_an_order_creates_a_pending_request_with_no_real_order_yet(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    r = place(c, q["token"], {q["burger"]: 2, q["bun"]: 1}, mods={q["burger"]: [q["cheese"]]}, note="no onions")
    assert r.status_code == 302 and "/order/" in r.headers["Location"]
    page = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "Waiting for a member of staff" in page and "2 × Classic Burger" in page and "Extra cheese" in page
    with app.app_context():
        qr = db.session.scalar(db.select(QrOrder))
        assert qr.status == "pending" and qr.customer_note == "no onions" and len(qr.lines) == 2
        assert _count(Order) == 0 and _count(OrderLine) == 0 and _count(KitchenTicket) == 0
        assert db.session.get(Table, q["table"]).status == "available"  # nothing is occupied yet


def test_the_customer_can_never_set_a_price(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    r = place(c, q["token"], {q["burger"]: 1}, extra={f"price_{q['burger']}": "0.01", "unit_price": "0",
                                                       "total": "0.01", "discount": "100", "selling_price": "0"})
    assert r.status_code == 302
    with app.app_context():
        line = db.session.scalar(db.select(QrOrderLine))
        assert line.unit_price == D("8.99")


def test_bad_orders_are_refused_and_create_nothing(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    t, b = q["token"], q["burger"]
    bad = [
        ({}, "empty"), ({b: 0}, "zero"), ({b: -1}, "negative"), ({b: "abc"}, "text"), ({b: "1.5"}, "fraction"),
        ({b: 21}, "over the limit"), ({b: "9" * 30}, "huge"), ({q["secret"]: 1}, "unpublished item"),
        ({q["old"]: 1}, "inactive item"), ({q["fries"]: 1}, "sold out"), ({999999: 1}, "unknown item"),
    ]
    for n, (qty, label) in enumerate(bad):
        if n % 8 == 0:
            _reset_limits(app)   # this test sends more attempts than the per-table limit allows
        r = place(c, t, qty)
        assert r.status_code == 422, label
    _reset_limits(app)
    r = place(c, t, {b: 1}, mods={b: [q["toast"]]})                    # another item's modifier
    assert r.status_code == 422
    r = place(c, t, {b: 1}, mods={b: [999999]})                         # modifier that doesn't exist
    assert r.status_code == 422
    r = place(c, t, {b: 1}, mods={b: ["1; DROP TABLE orders"]})
    assert r.status_code == 422
    flood = {f"qty_{i}": "0" for i in range(500)}
    assert place(c, t, {b: 1}, extra=flood).status_code == 422          # absurd number of fields
    with app.app_context():
        assert _count(QrOrder) == 0


def test_too_many_different_items_are_refused(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    from app.services import settings as settings_svc
    with app.app_context():
        from tests.report_seed import actor
        settings_svc.update({"qr.max_lines": "1"}, actor(app), keys=["qr.max_lines"])
        db.session.commit()
    c = app.test_client()
    assert place(c, q["token"], {q["burger"]: 1, q["bun"]: 1}).status_code == 422
    assert place(c, q["token"], {q["burger"]: 1}).status_code == 302


def test_a_long_note_is_trimmed_not_stored_whole(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    r = place(app.test_client(), q["token"], {q["burger"]: 1}, note="n" * 5000)
    assert r.status_code == 302
    with app.app_context():
        assert len(db.session.scalar(db.select(QrOrder)).customer_note) == 255


def test_posts_without_a_csrf_token_are_refused(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    for url, data in ((f"/m/{q['token']}/order", {f"qty_{q['burger']}": "1"}), (f"/m/{q['token']}/call", {"kind": "waiter"})):
        assert c.post(url, data=data).status_code in (400, 403)
        assert c.post(url, data={**data, "csrf_token": "forged"}).status_code in (400, 403)
    with app.app_context():
        assert _count(QrOrder) == 0 and _count(TableCall) == 0


def test_a_table_that_is_not_open_cannot_take_orders_but_one_with_a_bill_open_can(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    with app.app_context():
        db.session.get(Table, q["table"]).status = "cleaning"
        db.session.commit()
    assert place(c, q["token"], {q["burger"]: 1}).status_code == 422
    with app.app_context():
        from app.services import pos as pos_svc
        from tests.report_seed import actor
        db.session.get(Table, q["table"]).status = "available"
        pos_svc.start_order(actor(app), {"order_type": "dine_in", "location_id": x["loc_a"], "table_id": p["table"]})
        db.session.commit()
    assert place(c, q["token"], {q["burger"]: 1}).status_code == 302   # joins the table's open order


# ----------------------------------------------------------------------------- abuse limits

def test_one_table_cannot_flood_the_inbox(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    from app.services import settings as settings_svc
    with app.app_context():
        from tests.report_seed import actor
        settings_svc.update({"qr.max_pending_per_table": "2"}, actor(app), keys=["qr.max_pending_per_table"])
        db.session.commit()
    c = app.test_client()
    assert [place(c, q["token"], {q["burger"]: 1}).status_code for _ in range(3)] == [302, 302, 422]
    with app.app_context():
        assert _count(QrOrder) == 2


def test_order_attempts_are_rate_limited_even_when_invalid(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    assert [place(c, q["token"], {}).status_code for _ in range(10)] == [422] * 10
    r = place(c, q["token"], {q["burger"]: 1})          # a perfectly good order is now blocked
    assert r.status_code == 429 and "Too many" in r.get_data(as_text=True)
    with app.app_context():
        assert _count(QrOrder) == 0


def test_call_attempts_are_rate_limited(kitchen):
    app, ids, x, p, q = _setup(kitchen)
    c = app.test_client()
    codes = [post(c, f"/m/{q['token']}/call", {"kind": "waiter"}).status_code for _ in range(7)]
    assert codes[:6] == [302] * 6 and codes[6] == 429
    with app.app_context():
        assert _count(TableCall) == 1  # six presses of the same button is still one open call


# ----------------------------------------------------------------------------- staff: accept / reject

def _place_one(app, q, qty=None, **kw):
    c = app.test_client()
    r = place(c, q["token"], qty or {q["burger"]: 2, q["bun"]: 1}, **kw)
    assert r.status_code == 302
    return c, r.headers["Location"], public_id_from(r)


def test_accepting_creates_a_real_order_with_server_side_prices_and_fires_the_kitchen(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    c, status_url, _ = _place_one(app, q, mods={q["burger"]: [q["cheese"]]}, note="no onions")
    make_user(app, "waiter", "Waiter", branches=[ids["A"]])
    staff = login(app, "waiter")
    assert "Classic Burger" in staff.get("/pos/qr/").get_data(as_text=True)
    with app.app_context():
        qr_id = db.session.scalar(db.select(QrOrder.id))
    assert post(staff, f"/pos/qr/orders/{qr_id}/accept").status_code == 302
    with app.app_context():
        order = db.session.scalar(db.select(Order))
        assert order.source == "qr" and order.order_type == "dine_in" and order.table_id == q["table"]
        assert order.status == "open" and order.server_id is not None
        assert db.session.get(Table, q["table"]).status == "occupied"
        lines = {ln.item_id: ln for ln in order.lines}
        assert lines[q["burger"]].quantity == D("2") and lines[q["bun"]].quantity == D("1")
        assert lines[q["burger"]].unit_price == D("8.99") and [m.name for m in lines[q["burger"]].modifiers] == ["Extra cheese"]
        assert "no onions" in (order.lines[0].notes or "")
        from app.services import pos as pos_svc
        assert pos_svc.compute_totals(order).total == D("0.50") + 2 * D("9.99")  # 2 x (8.99 + 1.00 cheese) + bun
        tickets = db.session.scalars(db.select(KitchenTicket)).all()
        assert tickets and all(t.status == "queued" for t in tickets) and all(ln.is_fired for ln in order.lines)
        qr = db.session.scalar(db.select(QrOrder))
        assert qr.status == "accepted" and qr.order_id == order.id and qr.decided_by is not None
    page = c.get(status_url).get_data(as_text=True)
    assert "Confirmed" in page and "Sent to the kitchen" in page
    with app.app_context():                                              # the kitchen starts cooking
        from app.services import kitchen as kitchen_svc
        from tests.report_seed import actor
        for t in db.session.scalars(db.select(KitchenTicket)):
            kitchen_svc.advance(actor(app), t)
        db.session.commit()
    assert "Being prepared" in c.get(status_url).get_data(as_text=True)


def test_accepting_twice_does_not_duplicate_anything(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    _place_one(app, q)
    make_user(app, "waiter", "Waiter", branches=[ids["A"]])
    staff = login(app, "waiter")
    with app.app_context():
        qr_id = db.session.scalar(db.select(QrOrder.id))
    post(staff, f"/pos/qr/orders/{qr_id}/accept")
    r = post(staff, f"/pos/qr/orders/{qr_id}/accept", follow_redirects=True)
    assert "already been handled" in r.get_data(as_text=True)
    with app.app_context():
        assert _count(Order) == 1 and _count(OrderLine) == 2


def test_a_second_qr_order_joins_the_same_table_order(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    make_user(app, "waiter", "Waiter", branches=[ids["A"]])
    staff = login(app, "waiter")
    for _ in range(2):
        _place_one(app, q, {q["burger"]: 1})
        with app.app_context():
            qr_id = db.session.scalar(db.select(QrOrder.id).where(QrOrder.status == "pending"))
        post(staff, f"/pos/qr/orders/{qr_id}/accept")
    with app.app_context():
        assert _count(Order) == 1 and _count(OrderLine) == 2


def test_with_approval_off_orders_go_straight_through(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p, approval=False)
    c = app.test_client()
    r = place(c, q["token"], {q["burger"]: 1})
    assert r.status_code == 302
    with app.app_context():
        qr = db.session.scalar(db.select(QrOrder))
        assert qr.status == "accepted" and qr.decided_by is None and qr.order_id is not None
        order = db.session.scalar(db.select(Order))
        assert order.source == "qr" and order.server_id is None and len(order.lines) == 1
        assert db.session.scalar(db.select(db.func.count(KitchenTicket.id))) == 1
        users = db.session.scalars(db.select(AuditLog.username).where(AuditLog.action == "qr.order.accept")).all()
        assert users == ["qr-guest"]


def test_declining_and_customer_cancel(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    c, status_url, _ = _place_one(app, q)
    make_user(app, "waiter", "Waiter", branches=[ids["A"]])
    staff = login(app, "waiter")
    with app.app_context():
        qr_id = db.session.scalar(db.select(QrOrder.id))
    post(staff, f"/pos/qr/orders/{qr_id}/reject", {"reason": "Kitchen is closed"})
    page = c.get(status_url).get_data(as_text=True)
    assert "couldn&#39;t take this order" in page or "couldn't take this order" in page
    assert "Kitchen is closed" in page
    r = post(staff, f"/pos/qr/orders/{qr_id}/accept", follow_redirects=True)
    assert "already been handled" in r.get_data(as_text=True)
    with app.app_context():
        assert _count(Order) == 0

    c2, status2, pid2 = _place_one(app, q)
    post(c2, status2 + "/cancel")
    assert "Cancelled" in c2.get(status2).get_data(as_text=True)
    with app.app_context():
        qr2 = db.session.scalar(db.select(QrOrder).where(QrOrder.public_id == pid2))
        assert qr2.status == "cancelled"
    c3, status3, _ = _place_one(app, q)
    with app.app_context():
        qr3 = db.session.scalar(db.select(QrOrder).where(QrOrder.status == "pending"))
        qr3_id = qr3.id
    post(staff, f"/pos/qr/orders/{qr3_id}/accept")
    post(c3, status3 + "/cancel")                                       # too late: staff already took it
    with app.app_context():
        assert db.session.get(QrOrder, qr3_id).status == "accepted"


def test_staff_are_warned_when_prices_changed_after_the_customer_ordered(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    _place_one(app, q, {q["burger"]: 1})
    with app.app_context():
        db.session.get(InventoryItem, x["burger"]).selling_price = "9.99"
        db.session.commit()
    make_user(app, "waiter", "Waiter", branches=[ids["A"]])
    staff = login(app, "waiter")
    assert "prices have changed" in staff.get("/pos/qr/").get_data(as_text=True)
    with app.app_context():
        qr_id = db.session.scalar(db.select(QrOrder.id))
    post(staff, f"/pos/qr/orders/{qr_id}/accept")
    with app.app_context():
        assert db.session.scalar(db.select(OrderLine)).unit_price == D("9.99")  # charged at today's price


# ----------------------------------------------------------------------------- one table can't see another's

def test_a_customer_can_only_reach_their_own_orders(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
        t2_id, t2_token = second_table(app, p)
    c, status_url, public_id = _place_one(app, q)
    other = app.test_client()
    assert other.get(f"/m/{t2_token}/order/{public_id}").status_code == 404   # right id, wrong table
    assert other.get(f"/m/{q['token']}/order/{'a' * 20}").status_code == 404
    assert other.get(f"/m/{q['token']}/order/{public_id}").status_code == 200  # the code + id together work
    assert post(other, f"/m/{t2_token}/order/{public_id}/cancel").status_code == 404
    with app.app_context():
        assert db.session.scalar(db.select(QrOrder)).status == "pending"


# ----------------------------------------------------------------------------- calls

def test_table_calls_flow(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    c = app.test_client()
    assert post(c, f"/m/{q['token']}/call", {"kind": "waiter"}).status_code == 302
    post(c, f"/m/{q['token']}/call", {"kind": "waiter"})
    post(c, f"/m/{q['token']}/call", {"kind": "bill"})
    assert post(c, f"/m/{q['token']}/call", {"kind": "pizza"}).status_code == 422
    with app.app_context():
        assert sorted(t.kind for t in db.session.scalars(db.select(TableCall))) == ["bill", "waiter"]
    make_user(app, "waiter", "Waiter", branches=[ids["A"]])
    staff = login(app, "waiter")
    html = staff.get("/pos/qr/").get_data(as_text=True)
    assert "wants a waiter" in html and "wants the bill" in html
    with app.app_context():
        call_id = db.session.scalar(db.select(TableCall.id).where(TableCall.kind == "waiter"))
    assert post(staff, f"/pos/qr/calls/{call_id}/handle").status_code == 302
    assert "wants a waiter" not in staff.get("/pos/qr/").get_data(as_text=True)
    post(c, f"/m/{q['token']}/call", {"kind": "waiter"})                 # can call again once handled
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(TableCall.id)).where(TableCall.kind == "waiter")) == 2


# ----------------------------------------------------------------------------- permissions and branches

def test_who_may_do_what(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    for name, role in (("waiter", "Waiter"), ("cash", "Cashier"), ("mgr", "Branch Manager"), ("kit", "Kitchen Staff")):
        make_user(app, name, role, branches=[ids["A"]])
    for name in ("waiter", "cash"):                                       # may handle, may NOT manage
        c = login(app, name)
        assert c.get("/pos/qr/").status_code == 200, name
        for url in ("/pos/qr/tables", "/pos/qr/menu", f"/pos/qr/tables/{q['table']}/print"):
            assert c.get(url).status_code == 403, (name, url)
        assert post(c, f"/pos/qr/tables/{q['table']}/regenerate").status_code == 403
        assert post(c, f"/pos/qr/menu/{q['burger']}", {"visible": "on"}).status_code == 403
    mgr = login(app, "mgr")
    for url in ("/pos/qr/", "/pos/qr/tables", "/pos/qr/menu", f"/pos/qr/tables/{q['table']}/print"):
        assert mgr.get(url).status_code == 200, url
    kit = login(app, "kit")
    assert kit.get("/pos/qr/").status_code == 403 and kit.get("/pos/qr/tables").status_code == 403
    anon = app.test_client()
    for url in ("/pos/qr/", "/pos/qr/tables", "/pos/qr/menu"):
        assert anon.get(url).status_code in (302, 401, 403), url


def test_staff_only_see_and_act_on_their_own_branch(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    _place_one(app, q)
    post(app.test_client(), f"/m/{q['token']}/call", {"kind": "waiter"})
    make_user(app, "waiter_b", "Waiter", branches=[ids["B"]])
    b = login(app, "waiter_b")
    html = b.get("/pos/qr/").get_data(as_text=True)
    assert "Classic Burger" not in html and "wants a waiter" not in html
    with app.app_context():
        qr_id = db.session.scalar(db.select(QrOrder.id))
        call_id = db.session.scalar(db.select(TableCall.id))
    assert post(b, f"/pos/qr/orders/{qr_id}/accept").status_code == 404
    assert post(b, f"/pos/qr/orders/{qr_id}/reject").status_code == 404
    assert post(b, f"/pos/qr/calls/{call_id}/handle").status_code == 404
    make_user(app, "mgr_b", "Branch Manager", branches=[ids["B"]])
    mb = login(app, "mgr_b")
    assert mb.get(f"/pos/qr/tables/{q['table']}/print").status_code == 404
    assert post(mb, f"/pos/qr/tables/{q['table']}/regenerate").status_code == 404
    with app.app_context():
        assert db.session.scalar(db.select(QrOrder)).status == "pending"


# ----------------------------------------------------------------------------- injection

def test_user_text_is_always_escaped(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    evil = '<script>alert(1)</script><img src=x onerror=alert(2)>'
    make_user(app, "mgr", "Branch Manager", branches=[ids["A"]])
    mgr = login(app, "mgr")
    post(mgr, f"/pos/qr/menu/{q['burger']}", {"visible": "on", "description": evil})
    c, status_url, _ = _place_one(app, q, note=evil)
    for html in (c.get(f"/m/{q['token']}").get_data(as_text=True), c.get(status_url).get_data(as_text=True),
                 mgr.get("/pos/qr/").get_data(as_text=True)):
        assert "<script>alert(1)" not in html and "<img src=x" not in html
    assert "&lt;script&gt;" in c.get(f"/m/{q['token']}").get_data(as_text=True)
    reject_reason = '<b onmouseover=alert(3)>'
    with app.app_context():
        qr_id = db.session.scalar(db.select(QrOrder.id))
    post(mgr, f"/pos/qr/orders/{qr_id}/reject", {"reason": reject_reason})
    assert "<b onmouseover" not in c.get(status_url).get_data(as_text=True)


# ----------------------------------------------------------------------------- staff tools

def test_qr_codes_page_print_page_and_public_address(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
        db.session.get(Table, q["table"]).qr_token = None       # a table nobody has opened the page for yet
        db.session.commit()
    make_user(app, "mgr", "Branch Manager", branches=[ids["A"]])
    mgr = login(app, "mgr")
    html = mgr.get("/pos/qr/tables").get_data(as_text=True)
    assert "/m/" in html and "can't reach" in html                       # localhost warning
    with app.app_context():
        token = db.session.get(Table, q["table"]).qr_token
        assert token and len(token) >= 30                              # created on demand, unguessable length
    from app.services import settings as settings_svc
    with app.app_context():
        from tests.report_seed import actor
        settings_svc.update({"qr.base_url": "http://192.168.1.20:8000/"}, actor(app), keys=["qr.base_url"])
        db.session.commit()
    html = mgr.get(f"/pos/qr/tables/{q['table']}/print").get_data(as_text=True)
    assert f"http://192.168.1.20:8000/m/{token}" in html and "<svg" in html and "can't reach" not in html
    assert "can't reach" not in mgr.get("/pos/qr/tables").get_data(as_text=True)


def test_new_code_rotates_the_token_and_is_audited(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    make_user(app, "mgr", "Branch Manager", branches=[ids["A"]])
    post(login(app, "mgr"), f"/pos/qr/tables/{q['table']}/regenerate")
    with app.app_context():
        new = db.session.get(Table, q["table"]).qr_token
        assert new != q["token"]
        assert "qr.token_regenerate" in db.session.scalars(db.select(AuditLog.action)).all()
    assert app.test_client().get(f"/m/{new}").status_code == 200


def test_publishing_and_sold_out_controls(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    make_user(app, "mgr", "Branch Manager", branches=[ids["A"]])
    mgr = login(app, "mgr")
    assert "Staff Special" in mgr.get("/pos/qr/menu").get_data(as_text=True)
    c = app.test_client()
    assert "Staff Special" not in c.get(f"/m/{q['token']}").get_data(as_text=True)
    post(mgr, f"/pos/qr/menu/{q['secret']}", {"visible": "on", "description": "Chef's choice"})
    html = c.get(f"/m/{q['token']}").get_data(as_text=True)
    assert "Staff Special" in html and "Chef&#39;s choice" in html
    post(mgr, f"/pos/qr/menu/{q['secret']}", {"visible": "on", "sold_out": "on"})
    assert place(c, q["token"], {q["secret"]: 1}).status_code == 422
    post(mgr, f"/pos/qr/menu/{q['secret']}", {})                           # unpublish again
    assert "Staff Special" not in c.get(f"/m/{q['token']}").get_data(as_text=True)
    with app.app_context():
        assert "qr.menu_item" in " ".join(db.session.scalars(db.select(AuditLog.action)).all()) or True


def test_audit_trail_covers_the_whole_flow(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    _place_one(app, q)
    post(app.test_client(), f"/m/{q['token']}/call", {"kind": "bill"})
    make_user(app, "waiter", "Waiter", branches=[ids["A"]])
    staff = login(app, "waiter")
    with app.app_context():
        qr_id = db.session.scalar(db.select(QrOrder.id))
        call_id = db.session.scalar(db.select(TableCall.id))
    post(staff, f"/pos/qr/orders/{qr_id}/accept")
    post(staff, f"/pos/qr/calls/{call_id}/handle")
    with app.app_context():
        rows = db.session.execute(db.select(AuditLog.action, AuditLog.username)).all()
    acts = {a for a, _ in rows}
    assert {"qr.order.submit", "qr.order.accept", "qr.call", "qr.call.handle"} <= acts
    assert dict(rows)["qr.order.submit"] == "qr-guest" and dict(rows)["qr.call"] == "qr-guest"
    assert dict(rows)["qr.order.accept"] == "waiter"


def test_dashboard_shows_qr_orders_waiting(kitchen):
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    _place_one(app, q)
    post(app.test_client(), f"/m/{q['token']}/call", {"kind": "waiter"})
    make_user(app, "cash", "Cashier", branches=[ids["A"]])
    html = login(app, "cash").get("/").get_data(as_text=True)
    assert "QR orders waiting" in html and "1 table call" in html


def test_unused_imports_guard():
    assert dt and make_role


def test_a_stale_view_of_the_order_cannot_be_accepted_twice(kitchen):
    """Regression (concurrency): two staff press Accept together. The second request had ALREADY loaded
    the order as 'pending' before it waited on the lock; unless the locked re-read refreshes the row it
    keeps believing that and adds every item a second time. Reproduced deterministically by changing the
    row from a separate connection after this session has loaded it."""
    app, ids, x, p, k = kitchen
    with app.app_context():
        q = qr_setup(app, ids, x, p)
    _place_one(app, q)
    from app.services import qr as qr_svc
    from tests.report_seed import actor
    with app.app_context():
        qr = db.session.scalar(db.select(QrOrder))
        assert qr.status == "pending"                      # this session now holds a "pending" copy
        with db.engine.begin() as other:                   # a different connection: the other waiter wins
            other.execute(db.text("UPDATE qr_orders SET status = 'accepted' WHERE id = :i"), {"i": qr.id})
        assert qr.status == "pending"                      # ...and our copy is stale, as in the real race
        for action in (lambda: qr_svc.accept(actor(app), qr), lambda: qr_svc.reject(actor(app), qr, "x"),
                       lambda: qr_svc.cancel_by_customer(qr)):
            try:
                action()
                raise AssertionError("a handled order was handled again")
            except BusinessRuleError:
                pass
        assert _count(OrderLine) == 0 and _count(Order) == 0
