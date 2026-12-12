"""Seeds one of everything a report might show, through the real services."""
import datetime as dt

from app.core.money import D
from app.extensions import db
from app.models.inventory import InventoryItem, Location
from app.models.pos import Customer
from app.models.purchasing import Supplier


def actor(app):
    from app.models.auth import User
    u = db.session.scalar(db.select(User).where(User.username == "actor"))
    if u is None:
        from tests.helpers import make_user
        make_user(app, "actor", "Super Admin", all_branches=True)
        u = db.session.scalar(db.select(User).where(User.username == "actor"))
    return u


def seed_activity(app, ids, x, f):
    """Returns a dict of the key records. Everything is dated today (branch A)."""
    from app.services import cash as cash_svc
    from app.services import expenses as expense_svc
    from app.services import hr as hr_svc
    from app.services import inventory as inv_svc
    from app.services import pos as pos_svc
    from app.services import purchasing as buy_svc
    from app.services import refunds as refund_svc
    from app.services import settings as settings_svc

    a = actor(app)
    db.session.get(InventoryItem, x["burger"]).tax_rate_pct = None
    settings_svc.update({"tax.rate_pct": "0", "loyalty.enabled": "on", "loyalty.earn_rate": "1"}, a,
                        keys=["tax.rate_pct", "loyalty.enabled", "loyalty.earn_rate"])
    loc = db.session.get(Location, x["loc_a"])
    beef = db.session.get(InventoryItem, x["beef"])

    def sale(qty, customer=None, pay=None):
        order = pos_svc.start_order(a, {"order_type": "takeaway", "location_id": x["loc_a"]})
        pos_svc.add_line(a, order, {"item_id": x["burger"], "quantity": str(qty)})
        if customer:
            pos_svc.set_customer(a, order, customer.id)
        db.session.commit()
        total = pos_svc.compute_totals(order).total
        payments = [{"method": "card", "amount": str(total if pay is None else pay)}] if (pay is None or pay > 0) else []
        inv = pos_svc.complete_sale(a, order, payments)
        db.session.commit()
        return inv

    joe = Customer(name="Regular Joe", phone="555-0100")
    db.session.add(joe)
    db.session.commit()
    invoice1 = sale(2)                       # 17.98, cogs 2.40
    invoice2 = sale(1, customer=joe, pay=3)  # 8.99 of which 5.99 goes on Joe's account
    expense_svc.create(a, {"branch_id": str(ids["A"]), "category_id": str(f["category"]), "amount": "5.00",
                           "method": "card", "expense_date": dt.date.today().isoformat(),
                           "description": "Gas bill"})
    refund_svc.create_refund(a, invoice1, {"reason": "Wrong order",
                             "lines": [{"order_line_id": invoice1.order.lines[0].id, "quantity": "1"}],
                             "payments": [{"method": "card", "amount": "8.99"}]})
    inv_svc.receive_stock(item=beef, location=loc, quantity="1000", unit_cost="0.01", actor=a)
    inv_svc.record_wastage(item=beef, location=loc, quantity="100", reason="dropped", actor=a)

    supplier = Supplier(code="ACME", name="Acme Foods", payment_terms_days=14)
    db.session.add(supplier)
    db.session.commit()
    po = buy_svc.create_po(a, {"supplier_id": str(supplier.id), "location_id": str(x["loc_a"]),
                               "lines": [{"item_id": str(x["beef"]), "quantity": "500", "unit_cost": "0.01"}]})
    db.session.commit()
    buy_svc.submit_po(a, po)
    buy_svc.receive_po(a, po, [{"po_line_id": po.lines[0].id, "quantity": "500",
                                "expiry_date": dt.date.today() + dt.timedelta(days=3)}])
    buy_svc.create_invoice(a, po, {"invoice_number": "A-1", "subtotal": "5.00"})
    emp = hr_svc.create(a, {"branch_id": str(ids["A"]), "full_name": "Maria Lopez", "position": "Waiter"})
    db.session.commit()
    rec = hr_svc.clock_in(a, emp)
    db.session.commit()
    hr_svc.clock_out(a, rec)
    shift = hr_svc.save_shift(a, {"branch_id": str(ids["A"]), "name": "Morning", "start_time": "08:00",
                                  "end_time": "16:00"})
    hr_svc.assign(a, shift, emp, dt.date.today())
    cash_svc.open_session(a, loc, "50.00")
    db.session.commit()
    return {"invoice1": invoice1, "invoice2": invoice2, "customer": joe, "supplier": supplier, "po": po,
            "today": dt.date.today(), "tomorrow_free": D("0")}
