"""Import every model module here so Alembic autogenerate sees all tables."""
from .audit import AuditLog  # noqa: F401
from .auth import Branch, Permission, Role, User, UserSession  # noqa: F401
from .expenses import Expense, ExpenseCategory  # noqa: F401
from .hr import AttendanceRecord, Employee, Shift, ShiftAssignment  # noqa: F401
from .inventory import (  # noqa: F401
    InventoryCategory,
    InventoryItem,
    ItemPackagingUnit,
    Location,
    Recipe,
    RecipeLine,
    StockBalance,
    StockBatch,
    StockMovement,
    UnitOfMeasure,
)
from .kitchen import KitchenStation, KitchenTicket, KitchenTicketLine  # noqa: F401
from .pos import (  # noqa: F401
    CashMovement,
    CashRegisterSession,
    Customer,
    Floor,
    Invoice,
    Order,
    OrderLine,
    OrderLineModifier,
    Payment,
    ProductModifier,
    Table,
)
from .purchasing import (  # noqa: F401
    PurchaseInvoice,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    PurchaseReturn,
    PurchaseReturnLine,
    Supplier,
    SupplierBalance,
    SupplierItem,
    SupplierLedgerEntry,
    SupplierPayment,
)
from .qr import QrOrder, QrOrderLine, TableCall  # noqa: F401
from .settings import Setting  # noqa: F401
from .system import SchemaMeta  # noqa: F401
