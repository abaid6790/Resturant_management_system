from __future__ import annotations

import datetime as dt

from flask import Blueprint, Response, g, render_template, request

from app.core.authz import require
from app.core.dates import as_date
from app.core.errors import NotFoundError, PermissionDeniedError
from app.extensions import db
from app.models.auth import User
from app.models.inventory import InventoryCategory, InventoryItem
from app.models.pos import Customer
from app.models.purchasing import Supplier
from app.services import branches as branch_svc
from app.services import report_defs as defs
from app.services import report_export as export
from app.services import reporting as svc
from app.services import users as users_svc

bp = Blueprint("reports", __name__, url_prefix="/reports")

PER_PAGE = 50
MIMES = {"csv": "text/csv; charset=utf-8",
         "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         "pdf": "application/pdf"}


def _date_args(default_days=30):
    today = dt.date.today()
    date_from = as_date(request.args.get("from")) or today - dt.timedelta(days=default_days)
    date_to = as_date(request.args.get("to")) or today
    return date_from, date_to


@bp.get("/profit-and-loss")
@require("reports.financial")
def profit_and_loss():
    date_from, date_to = _date_args()
    branch_id = request.args.get("branch_id", type=int)
    pl = svc.profit_and_loss(g.user, branch_id=branch_id, date_from=date_from, date_to=date_to)
    return render_template("reports/profit_and_loss.html", pl=pl, date_from=date_from, date_to=date_to,
                           branch_id=branch_id, branches=branch_svc.visible_branches(g.user))


@bp.get("/daily-closing")
@require("reports.view")
def daily_closing():
    on_date = as_date(request.args.get("date")) or dt.date.today()
    branch_id = request.args.get("branch_id", type=int)
    data = svc.daily_closing(g.user, branch_id=branch_id, on_date=on_date)
    return render_template("reports/daily_closing.html", on_date=on_date, branch_id=branch_id,
                           branches=branch_svc.visible_branches(g.user), **data)


@bp.get("/employee-sales")
@require("reports.view")
def employee_sales():
    date_from, date_to = _date_args()
    branch_id = request.args.get("branch_id", type=int)
    rows = svc.sales_by_employee(g.user, branch_id=branch_id, date_from=date_from, date_to=date_to)
    return render_template("reports/employee_sales.html", rows=rows, date_from=date_from,
                           date_to=date_to, branch_id=branch_id,
                           branches=branch_svc.visible_branches(g.user))


@bp.get("/")
@require("reports.view")
def index():
    groups: dict[str, list] = {}
    for d in defs.visible_reports(g.user):
        groups.setdefault(d.group, []).append(d)
    return render_template("reports/index.html", groups=groups)


def _filter_lists():
    return {
        "branches": branch_svc.visible_branches(g.user),
        "categories": list(db.session.scalars(db.select(InventoryCategory).order_by(InventoryCategory.name))),
        "items": list(db.session.scalars(db.select(InventoryItem).where(InventoryItem.is_active.is_(True))
                                         .order_by(InventoryItem.name).limit(1000))),
        "suppliers": list(db.session.scalars(db.select(Supplier).order_by(Supplier.name))),
        "customers": list(db.session.scalars(db.select(Customer).order_by(Customer.name).limit(1000))),
        # only staff the viewer is allowed to see, so the dropdown can't reveal other branches' people
        "users": list(db.session.scalars(users_svc.visible_stmt(g.user).where(User.is_active.is_(True))
                                         .order_by(User.full_name))),
    }


def _subtitle(defn, f):
    bits = []
    if "date" in defn.filters:
        bits.append(f"{f.date_from} to {f.date_to}")
    if f.branch_id:
        bits.append(f"branch #{f.branch_id}")
    if f.q:
        bits.append(f"search: {f.q}")
    return " · ".join(bits) or "All data"


@bp.get("/<key>")
@require("reports.view")
def view(key):
    defn = defs.REGISTRY.get(key)
    if defn is None:
        raise NotFoundError("Report not found.")
    if not g.user.has_permission(defn.permission):
        raise PermissionDeniedError("You do not have permission to view this report.")

    f = defs.Filters.from_args(request.args)
    rows, totals, sort, direction = defs.run(defn, g.user, f, request.args.get("sort"),
                                             request.args.get("dir"))

    fmt = request.args.get("format")
    if fmt:
        if fmt not in MIMES:
            raise NotFoundError("Unknown export format.")
        if not g.user.has_permission("reports.export"):
            raise PermissionDeniedError("You do not have permission to export reports.")
        sub = _subtitle(defn, f)
        data = (export.to_csv(defn, rows, totals) if fmt == "csv" else
                export.to_xlsx(defn, rows, totals, sub) if fmt == "xlsx" else
                export.to_pdf(defn, rows, totals, sub))
        from app.services import audit
        audit.log("report.export", "reports", record_type="report", record_id=key,
                  after={"format": fmt, "rows": len(rows)})
        db.session.commit()
        filename = f"{key}-{dt.date.today()}.{fmt}"
        return Response(data, mimetype=MIMES[fmt],
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    page = max(1, request.args.get("page", 1, type=int))
    pages = max(1, -(-len(rows) // PER_PAGE))
    page = min(page, pages)
    shown = rows[(page - 1) * PER_PAGE: page * PER_PAGE]
    body, foot = export.table_rows(defn, shown, totals if page == pages else {})
    return render_template("reports/report.html", defn=defn, f=f, body=body, foot=foot, total_rows=len(rows),
                           page=page, pages=pages, sort=sort, direction=direction,
                           can_export=g.user.has_permission("reports.export"),
                           args={k: v for k, v in request.args.items() if k not in ("page", "format")},
                           **_filter_lists())
