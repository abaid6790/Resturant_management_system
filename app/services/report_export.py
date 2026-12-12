"""Turn any report's rows into CSV, Excel or PDF bytes, and into display strings for HTML."""
from __future__ import annotations

import csv
import datetime as dt
import io
from decimal import Decimal

from app.services.report_defs import DATE, DATETIME, INT, MONEY, PCT, QTY, ReportDef


def display(value, kind) -> str:
    """Human-readable text for a cell (used by the HTML table and the PDF)."""
    if value is None:
        return ""
    if kind == MONEY:
        return f"{Decimal(value):,.2f}"
    if kind == QTY:
        text = f"{Decimal(value):,.4f}".rstrip("0").rstrip(".")
        return text or "0"
    if kind == PCT:
        return f"{Decimal(value):,.2f}%"
    if kind == INT:
        return f"{int(value):,}"
    if kind == DATETIME and isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if kind == DATE and isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()[:10]
    return str(value)


def raw(value, kind):
    """Machine-readable cell value (CSV/Excel keep real numbers and dates, never display text)."""
    if value is None:
        return ""
    if kind == DATETIME and isinstance(value, dt.datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    return value


def table_rows(defn: ReportDef, rows, totals):
    body = [[display(r.get(c["key"]), c["kind"]) for c in defn.columns] for r in rows]
    foot = None
    if totals:
        foot = [display(totals[c["key"]], c["kind"]) if c["key"] in totals else ("Total" if i == 0 else "")
                for i, c in enumerate(defn.columns)]
    return body, foot


def to_csv(defn: ReportDef, rows, totals) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c["label"] for c in defn.columns])
    for r in rows:
        w.writerow([_csv_cell(raw(r.get(c["key"]), c["kind"])) for c in defn.columns])
    if totals:
        w.writerow([totals[c["key"]] if c["key"] in totals else ("Total" if i == 0 else "")
                    for i, c in enumerate(defn.columns)])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")  # BOM so Excel opens it as UTF-8


def _csv_cell(v):
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v  # neutralise spreadsheet formula injection from user-entered text
    return v


def to_xlsx(defn: ReportDef, rows, totals, subtitle="") -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    wb = Workbook()
    ws = wb.active
    ws.title = defn.title[:31]
    ws.append([defn.title])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([subtitle])
    ws.append([])
    ws.append([c["label"] for c in defn.columns])
    for cell in ws[4]:
        cell.font = Font(bold=True)
    fmt = {MONEY: "#,##0.00", PCT: '0.00"%"', QTY: "#,##0.####", INT: "#,##0", DATE: "yyyy-mm-dd",
           DATETIME: "yyyy-mm-dd hh:mm"}
    for r in rows:
        ws.append([_xlsx_cell(raw(r.get(c["key"]), c["kind"])) for c in defn.columns])
    start = 5
    for ci, c in enumerate(defn.columns, start=1):
        if c["kind"] in fmt:
            for row in ws.iter_rows(min_row=start, min_col=ci, max_col=ci):
                row[0].number_format = fmt[c["kind"]]
        width = max([len(c["label"])] + [len(display(r.get(c["key"]), c["kind"])) for r in rows[:300]]) + 2
        ws.column_dimensions[ws.cell(row=4, column=ci).column_letter].width = min(width, 48)
        if c["kind"] in (MONEY, QTY, PCT, INT):
            for row in ws.iter_rows(min_row=4, min_col=ci, max_col=ci):
                row[0].alignment = Alignment(horizontal="right")
    if totals:
        ws.append([_xlsx_cell(totals[c["key"]]) if c["key"] in totals else ("Total" if i == 0 else "")
                   for i, c in enumerate(defn.columns)])
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
        for ci, c in enumerate(defn.columns, start=1):
            if c["kind"] in fmt:
                ws.cell(row=ws.max_row, column=ci).number_format = fmt[c["kind"]]
    ws.freeze_panes = "A5"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _xlsx_cell(v):
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return v


def to_pdf(defn: ReportDef, rows, totals, subtitle="") -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=10 * mm, rightMargin=10 * mm,
                            topMargin=10 * mm, bottomMargin=10 * mm, title=defn.title)
    styles = getSampleStyleSheet()
    body, foot = table_rows(defn, rows, totals)
    data = [[c["label"] for c in defn.columns]] + body + ([foot] if foot else [])
    if not body:
        data.insert(1, ["No data for these filters."] + [""] * (len(defn.columns) - 1))
    table = Table(data, repeatRows=1)
    style = [("FONTSIZE", (0, 0), (-1, -1), 7), ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#14302A")),
             ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#C8D0C9")),
             ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F6F3")]),
             ("VALIGN", (0, 0), (-1, -1), "TOP")]
    for i, c in enumerate(defn.columns):
        if c["kind"] in (MONEY, QTY, PCT, INT):
            style.append(("ALIGN", (i, 0), (i, -1), "RIGHT"))
    if foot:
        style += [("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("LINEABOVE", (0, -1), (-1, -1), 1, colors.black)]
    table.setStyle(TableStyle(style))
    doc.build([Paragraph(defn.title, styles["Title"]), Paragraph(subtitle, styles["Normal"]), Spacer(1, 6), table])
    return out.getvalue()
