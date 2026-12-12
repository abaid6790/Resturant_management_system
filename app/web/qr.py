"""Staff side of the QR menu: the inbox, printable codes, and what is published."""
from __future__ import annotations

import segno
from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from app.core.authz import require
from app.core.errors import BusinessRuleError, ValidationError
from app.extensions import db
from app.models.inventory import InventoryItem
from app.services import qr as svc

bp = Blueprint("qr", __name__, url_prefix="/pos/qr")


@bp.get("/")
@require("qr.handle")
def inbox():
    pending = svc.pending_orders(g.user)
    return render_template("qr/inbox.html", pending=pending, calls=svc.open_calls(g.user),
                           recent=svc.recent_decided(g.user), enabled=svc.enabled(),
                           totals={qr.id: (svc.snapshot_total(qr), svc.current_total(qr)) for qr in pending})


@bp.post("/orders/<int:qr_id>/accept")
@require("qr.handle")
def accept(qr_id):
    qr = svc.get_or_404(g.user, qr_id)
    try:
        order = svc.accept(g.user, qr)
        db.session.commit()
        flash(f"Accepted. It is on {order.order_number}.", "success")
    except (BusinessRuleError, ValidationError) as err:
        db.session.rollback()
        flash(err.message, "error")
    return redirect(url_for("qr.inbox"))


@bp.post("/orders/<int:qr_id>/reject")
@require("qr.handle")
def reject(qr_id):
    qr = svc.get_or_404(g.user, qr_id)
    try:
        svc.reject(g.user, qr, request.form.get("reason"))
        db.session.commit()
        flash("Order declined.", "success")
    except BusinessRuleError as err:
        db.session.rollback()
        flash(err.message, "error")
    return redirect(url_for("qr.inbox"))


@bp.post("/calls/<int:call_id>/handle")
@require("qr.handle")
def handle_call(call_id):
    call = svc.get_call_or_404(g.user, call_id)
    try:
        svc.handle_call(g.user, call)
        db.session.commit()
    except BusinessRuleError as err:
        db.session.rollback()
        flash(err.message, "error")
    return redirect(url_for("qr.inbox"))


@bp.get("/tables")
@require("qr.manage")
def tables():
    rows = []
    for t in svc.tables_for(g.user):
        rows.append({"table": t, "url": svc.table_url(t, request.host_url)})
    db.session.commit()  # tokens are created lazily the first time a table is listed
    return render_template("qr/tables.html", rows=rows, enabled=svc.enabled(),
                           local=any(svc.is_local_address(r["url"]) for r in rows))


@bp.post("/tables/<int:table_id>/regenerate")
@require("qr.manage")
def regenerate(table_id):
    t = svc.get_table_or_404(g.user, table_id)
    svc.regenerate_token(g.user, t)
    db.session.commit()
    flash(f"{t.name} has a new code. Every printed copy of the old one has stopped working.", "success")
    return redirect(url_for("qr.tables"))


@bp.get("/tables/<int:table_id>/print")
@require("qr.manage")
def print_code(table_id):
    t = svc.get_table_or_404(g.user, table_id)
    url = svc.table_url(t, request.host_url)
    db.session.commit()
    svg = segno.make(url, error="m").svg_inline(scale=6, border=2, dark="#000000", light="#ffffff")
    return render_template("qr/print.html", table=t, url=url, svg=svg, local=svc.is_local_address(url))


@bp.get("/menu")
@require("qr.manage")
def menu():
    return render_template("qr/menu_admin.html", items=svc.menu_items(g.user), enabled=svc.enabled())


@bp.post("/menu/<int:item_id>")
@require("qr.manage")
def set_menu(item_id):
    item = db.session.get(InventoryItem, item_id)
    if item is None:
        from app.core.errors import NotFoundError
        raise NotFoundError("Item not found.")
    svc.set_menu(g.user, item, visible=request.form.get("visible") == "on",
                 sold_out=request.form.get("sold_out") == "on",
                 description=request.form.get("description", ""))
    db.session.commit()
    flash(f"Saved {item.name}.", "success")
    return redirect(url_for("qr.menu"))
