"""The customer's side of the QR menu. Every view here is public (no sign-in), so each one resolves
the table from its unguessable token first and treats every failure as a plain 404."""
from __future__ import annotations

from flask import Blueprint, redirect, render_template, request, url_for
from werkzeug.datastructures import MultiDict

from app.core.authz import public
from app.core.errors import BusinessRuleError, NotFoundError, TooManyRequestsError, ValidationError
from app.extensions import db
from app.services import qr as svc
from app.services import settings as settings_svc

bp = Blueprint("menu", __name__, url_prefix="/m")


@bp.after_request
def _no_caching_no_referrer(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"  # the token is in the URL; never send it onward
    return resp


def _table(token):
    table = svc.table_for_token(token)
    if table is None:
        svc.note_failed_lookup(request.remote_addr)  # guessing codes gets an address blocked
        raise NotFoundError("This QR code is not valid.")
    return table


def _page(table, *, error=None, notice=None, status=200, form=None):
    return render_template("qr/menu.html", table=table, groups=svc.menu_for(table), error=error,
                           notice=notice, form=form if form is not None else MultiDict(),
                           welcome=settings_svc.get("restaurant.name"),
                           approval=bool(settings_svc.get("qr.require_approval"))), status


@bp.get("/<token>")
@public
def show(token):
    table = _table(token)
    return _page(table, notice=request.args.get("notice"))


@bp.post("/<token>/order")
@public
def place(token):
    table = _table(token)
    try:
        svc.check_order_limits(table, request.remote_addr)
        qr = svc.submit_order(table, request.form, request.remote_addr)
        db.session.commit()
    except TooManyRequestsError as err:
        db.session.rollback()
        return _page(table, error=err.message, status=429, form=request.form)
    except (ValidationError, BusinessRuleError) as err:
        db.session.rollback()
        return _page(table, error=err.message, status=422, form=request.form)
    return redirect(url_for("menu.status", token=token, public_id=qr.public_id))


@bp.get("/<token>/order/<public_id>")
@public
def status(token, public_id):
    table = _table(token)
    qr = svc.order_for_customer(table, public_id)
    if qr is None:
        svc.note_failed_lookup(request.remote_addr)
        raise NotFoundError("This order was not found.")
    return render_template("qr/status.html", table=table, qr=qr, view=svc.status_view(qr),
                           refresh=qr.status in ("pending", "accepted"))


@bp.post("/<token>/order/<public_id>/cancel")
@public
def cancel(token, public_id):
    table = _table(token)
    qr = svc.order_for_customer(table, public_id)
    if qr is None:
        raise NotFoundError("This order was not found.")
    try:
        svc.cancel_by_customer(qr)
        db.session.commit()
    except BusinessRuleError:
        db.session.rollback()
    return redirect(url_for("menu.status", token=token, public_id=public_id))


@bp.post("/<token>/call")
@public
def call(token):
    table = _table(token)
    kind = request.form.get("kind", "")
    try:
        svc.check_call_limits(table, request.remote_addr)
        svc.create_call(table, kind, request.remote_addr)
        db.session.commit()
    except TooManyRequestsError as err:
        db.session.rollback()
        return _page(table, error=err.message, status=429)
    except ValidationError as err:
        db.session.rollback()
        return _page(table, error=err.message, status=422)
    notice = "A member of staff is on their way." if kind == "waiter" else "We'll bring your bill shortly."
    return redirect(url_for("menu.show", token=token, notice=notice))

