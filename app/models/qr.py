from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.extensions import db

from .mixins import TimestampMixin

QTY = db.Numeric(16, 4)
MONEY = db.Numeric(14, 2)
QR_ORDER_STATUSES = ("pending", "accepted", "rejected", "cancelled")
TABLE_CALL_KINDS = ("waiter", "bill")
TABLE_CALL_STATUSES = ("open", "handled")


class QrOrder(TimestampMixin, db.Model):
    """What a customer asked for from their phone. It only becomes a real Order when staff accept
    it (or immediately, if the restaurant turned approval off). Prices are never taken from the
    customer: the lines store a snapshot for display, and the real price is read from the item
    when the order is created."""

    __tablename__ = "qr_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    public_id: Mapped[str] = mapped_column(String(64), unique=True)  # unguessable, shown in the status URL
    table_id: Mapped[int] = mapped_column(ForeignKey("tables.id", ondelete="RESTRICT"))
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(String(12), default="pending", server_default="pending")
    customer_note: Mapped[str | None] = mapped_column(String(255))
    reject_reason: Mapped[str | None] = mapped_column(String(255))
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id", ondelete="SET NULL"))
    ip: Mapped[str | None] = mapped_column(String(45))

    table = relationship("Table", lazy="joined")
    lines: Mapped[list[QrOrderLine]] = relationship(back_populates="qr_order", cascade="all, delete-orphan",
                                                    order_by="QrOrderLine.id")

    __table_args__ = (
        CheckConstraint("status in " + str(QR_ORDER_STATUSES), name="valid_qr_order_status"),
        Index("ix_qr_orders_branch_status", "branch_id", "status"),
    )


class QrOrderLine(db.Model):
    __tablename__ = "qr_order_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    qr_order_id: Mapped[int] = mapped_column(ForeignKey("qr_orders.id", ondelete="CASCADE"))
    item_id: Mapped[int] = mapped_column(ForeignKey("inventory_items.id", ondelete="RESTRICT"))
    item_name: Mapped[str] = mapped_column(String(160))  # snapshot, so the request still reads right later
    quantity: Mapped[object] = mapped_column(QTY)
    unit_price: Mapped[object] = mapped_column(MONEY)  # price the customer SAW (display only)
    modifiers: Mapped[list | None] = mapped_column(db.JSON)  # [{"id":..,"name":..,"price_delta":".."}]
    order_line_id: Mapped[int | None] = mapped_column(ForeignKey("order_lines.id", ondelete="SET NULL"))

    qr_order: Mapped[QrOrder] = relationship(back_populates="lines")
    item = relationship("InventoryItem")

    __table_args__ = (CheckConstraint("quantity > 0", name="positive_qr_line_qty"),)


class TableCall(TimestampMixin, db.Model):
    """'Call a waiter' / 'Request the bill' from the table's phone."""

    __tablename__ = "table_calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    table_id: Mapped[int] = mapped_column(ForeignKey("tables.id", ondelete="RESTRICT"))
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(10), default="open", server_default="open")
    handled_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(String(45))

    table = relationship("Table", lazy="joined")

    __table_args__ = (
        CheckConstraint("kind in " + str(TABLE_CALL_KINDS), name="valid_table_call_kind"),
        CheckConstraint("status in " + str(TABLE_CALL_STATUSES), name="valid_table_call_status"),
        Index("ix_table_calls_branch_status", "branch_id", "status"),
    )

