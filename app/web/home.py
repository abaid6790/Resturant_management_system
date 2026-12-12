import datetime as dt

from flask import Blueprint, g, render_template, request

from app.core.authz import can
from app.core.dates import as_date
from app.extensions import db
from app.models.audit import AuditLog
from app.models.auth import User
from app.models.inventory import InventoryCategory, InventoryItem
from app.services import dashboard as dashboard_svc
from app.services import users as users_svc

bp = Blueprint("home", __name__)


@bp.get("/")
def index():
    stats = {}
    if can("users.view"):
        stats["users"] = db.session.scalar(db.select(db.func.count(User.id)).where(User.is_active.is_(True)))
    recent = []
    if can("audit.view"):
        recent = list(db.session.scalars(db.select(AuditLog).order_by(AuditLog.id.desc()).limit(6)))

    dash = None
    if can("dashboard.view"):
        today = dt.date.today()
        date_from = as_date(request.args.get("from")) or today
        date_to = as_date(request.args.get("to")) or today
        if date_from > date_to:
            date_from, date_to = date_to, date_from
        branch_id = request.args.get("branch_id", type=int)
        if "branch_id" not in request.args and g.branch is not None:
            branch_id = g.branch.id  # default to the branch chosen in the top-bar switcher
        def num(key):
            v = request.args.get(key, "")
            return int(v) if v.isdigit() else None

        dash = dashboard_svc.build(g.user, branch_id=branch_id, date_from=date_from, date_to=date_to,
                                   include_financial=can("reports.financial"), category_id=num("category_id"),
                                   item_id=num("item_id"), user_id=num("user_id"),
                                   order_type=request.args.get("order_type", "").strip(),
                                   method=request.args.get("method", "").strip())
        dash["filters"] = {"category_id": num("category_id"), "item_id": num("item_id"),
                           "user_id": num("user_id"), "order_type": request.args.get("order_type", ""),
                           "method": request.args.get("method", "")}
        dash["categories"] = list(db.session.scalars(
            db.select(InventoryCategory).order_by(InventoryCategory.name)))
        dash["items"] = list(db.session.scalars(
            db.select(InventoryItem).where(InventoryItem.is_active.is_(True))
            .order_by(InventoryItem.name).limit(1000)))
        dash["users"] = list(db.session.scalars(
            users_svc.visible_stmt(g.user).where(User.is_active.is_(True)).order_by(User.full_name)))
    return render_template("home.html", stats=stats, recent=recent, dash=dash,
                           perm_count=len(g.user.permission_codes))
