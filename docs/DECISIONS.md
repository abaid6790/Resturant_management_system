# Architecture Decision Records

Status: **Accepted** = built into Phase 0. **Proposed** = default we will use unless you say otherwise; confirmed before the phase that needs it.

## ADR-001 Desktop architecture — Accepted
Flask server + PostgreSQL, with a thin PyWebView desktop window. Standalone mode starts the server on
localhost; client mode (`--server-url`) lets extra terminals (second cashier, kitchen display) attach to one
central server. Packaged with PyInstaller (Phase 10). One codebase serves both.

## ADR-002 Exact numerics — Accepted
PostgreSQL `NUMERIC`, Python `Decimal`; floats are rejected by `app.core.money.D()`.
| Kind | Precision | Constant |
|---|---|---|
| Money (prices, payments, tax, totals) | `NUMERIC(14,2)` | `MONEY_DP=2` |
| Stock quantities | `NUMERIC(14,4)` | `QTY_DP=4` |
| Unit costs (e.g. cost per gram) | `NUMERIC(18,6)` | `COST_DP=6` |
| Percent rates | `NUMERIC(9,4)` | `RATE_DP=4` |

Selling price is never used as inventory cost. Currency code/symbol are settings (Phase 1), but the number of
decimal places stays fixed at 2 for now; zero-decimal currencies would need a deliberate change to `money.py`.

## ADR-003 Rounding — Accepted
`ROUND_HALF_UP`. Each line amount is rounded once at line level; document totals are sums of rounded lines
(receipts always add up). Splits and order-level discount/tax spreading use `allocate()` (largest remainder), so
parts sum to the total exactly. Optional cash rounding is recorded as a separate adjustment line.

## ADR-004 Append-only ledgers and posting services — Accepted
Stock movements, customer/supplier ledgers, payments, cash-register entries and audit log are never edited or
deleted; corrections are reversals/adjustments. Business events (`complete_sale`, `receive_purchase`,
`process_return`, `transfer_stock`...) are single service functions that run in **one DB transaction**.
Documents snapshot price, tax, discount and unit cost at the time of the event.

## ADR-005 API conventions — Accepted
Base path `/api/v1`. Success: `{"data": ..., "meta": {...}}`. Error: `{"error": {"code","message","details"}, "request_id"}`.
Typed errors (`ValidationError`, `BusinessRuleError`, `ConflictError`, `PermissionDeniedError`, ...). Unhandled
errors never leak internals. Server-side pagination only (`page`, `per_page`, capped). Every response carries `X-Request-ID`.

## ADR-006 Migrations — Accepted
Alembic via Flask-Migrate, deterministic constraint names (`pk_/fk_/uq_/ck_/ix_`). Applied migrations are never
edited; tests run against the real migrations, not `create_all()`.

## ADR-007 Authentication and sessions — Accepted (Phase 1)
Argon2id hashing (cost is config; light only under test). Server-side sessions: the cookie holds a random token,
the database stores only its SHA-256, so sessions can be revoked instantly (logout, deactivation, role/branch
change, password change). Idle timeout (setting) plus a 24 h absolute limit. CSRF token required on every
non-GET request, including login (a missing token never matches). Account lockout (settings) plus a per-IP
login limiter; failures are indistinguishable for unknown users, wrong passwords and locked accounts.
Not built yet: cashier PIN quick-login (Phase 4, when the POS needs it).

## ADR-008 Frontend — Accepted, revised (Phase 1)
Server-rendered Jinja templates, one CSS file and a small vanilla-JS file (confirm dialog, toasts, menu). Works
offline inside the desktop window; no CDN. HTMX was proposed but is **not** used yet: plain forms are simpler
and more robust for admin screens. It will be introduced where it earns its place (POS, kitchen display).

## ADR-010 Access control — Accepted (Phase 1)
* **Default deny:** every view requires sign-in unless explicitly marked `@public`.
* **One permission catalogue for the whole system** (`app/core/permissions.py`), so roles are designed once;
  sensitive permissions are flagged. `@require("code")` enforces on the backend; menus merely reflect it.
* **No privilege escalation:** you can only grant permissions you hold, assign roles within your own access,
  and manage users whose access fits inside yours. Only a Super Admin can manage a Super Admin. Users cannot
  change their own role or branches. There is always at least one active Super Admin and one active branch.
* **Branch scoping:** `allowed_branch_ids()` / `branch_scope(stmt, column)` in `app/core/authz.py`. Every
  branch-owned query in later phases MUST use it. Hidden records answer 404, not 403.
* Users and branches are deactivated, never deleted, so history and audit references stay valid.

## ADR-011 Audit — Accepted (Phase 1)
Entries are added to the same DB transaction as the change they describe (commit/rollback together). A database
trigger rejects UPDATE and DELETE on `audit_logs`. Only changed fields are stored; secrets are never recorded.
Limits, stated honestly: a database superuser can still bypass a trigger, so production should run the app as a
non-superuser without TRUNCATE/ALTER rights on that table; a tamper-evident hash chain is planned for Phase 10.

## ADR-009 Costing — Proposed (Phase 2)
FIFO batch layers as the primary method; weighted average as an optional per-branch setting later.

## ADR-011a Settings updates are whole-form, by design — Accepted (Phase 1, note added Phase 3)
`settings.update()` validates every `REGISTRY` entry on a full submission (`keys=None`); a field
missing from the posted data is NOT treated as "leave unchanged" and can fail validation (e.g. a
required int with no value). This is deliberate: `settings.html` always renders an input for every
registered setting, so a real browser submission always includes all of them, and treating "absent"
as "keep the old value" would let a template that forgot to render a new field fail silently instead
of erroring. The cost: adding a new setting to the registry means updating any test that posts a
hand-written, full settings-form dict (`test_settings.py`, and similar dicts in later phases' tests
that reuse the same all-fields contract) to include it. `keys=[...]` remains the way to update a
specific subset without touching the rest (used by first-run setup and by tests).

## ADR-012 Units and packaging — Accepted (Phase 2)
Two layers: a small set of global units (g, kg, mg, ml, l, piece, dozen) convert within their kind
(weight/volume/count) via a fixed factor to that kind's base unit. Item-specific packaging (e.g.
"Box" = 24 of THIS item) lives on the item itself (`ItemPackagingUnit`), because the same word means
different quantities for different items. Stock is always held, and every ledger line always
recorded, in the item's own base stock unit; a recipe line can be written in any compatible global
unit and is converted before costing or consuming.

## ADR-013 Costing method — Accepted (Phase 2)
FIFO at the batch level (oldest `received_at` first) for actual consumption and COGS; a weighted
average of currently on-hand batches for display/theoretical costing (recipe cost, dashboard
figures), since that reads more naturally than "whichever layer happens to be oldest right now."
Items that don't track batches (`track_batches=False`) use a simple balance and the most recent
movement's unit cost — appropriate for low-value items where the batch bookkeeping isn't worth it.
Weighted-average, as an alternative to FIFO for consumption itself, remains a future per-branch
setting if needed (see the Phase 0 open questions), not built now.

## ADR-014 Semi-finished items = sub-recipes, not production orders — Accepted (Phase 2)
A semi-finished item (sauce, dough...) gets its own `Recipe`; a parent recipe can use it as an
ingredient, and `cost_of_recipe()` / `consume_for_output()` recurse through it (with a circular-BOM
guard). This was the open question at the end of Phase 1; the alternative — separate manufacturing/
production-order documents with their own yield and wastage tracking — was not built. Revisit if
kitchens need to batch-produce and hold stock of a semi-finished item independently of any one dish
(e.g. make 5 L of sauce this morning, sell it into several dishes over the week): that needs a
"production" posting distinct from "consume-on-demand," which the current model doesn't capture.

## ADR-015 Negative stock is an app-level rule, not a DB constraint — Accepted (Phase 2)
`stock_movements.new_balance` has no DB-level CHECK enforcing it non-negative (migration 0004 drops
the one migration 0003 first added). Going negative is a deliberate, permission-gated override
(`settings.inventory.allow_negative_stock`, off by default) enforced in `app/services/inventory.py`;
a hard DB constraint can't distinguish "blocked" from "allowed via setting." Batch quantities
(`qty_remaining >= 0` and `<= qty_received`) remain hard DB constraints, since those must never be
violated regardless of settings.

## ADR-016 Purchase approval is a setting, not a fixed workflow — Accepted (Phase 3)
`settings.purchasing.require_approval` (off by default). Off: submitting a draft PO approves it
immediately (the submitter and approver can be the same person). On: submitting moves a PO to
`submitted`, and a separate `purchases.approve` permission is required to move it to `approved`
before it can be received — enforced in the service (`approve_po` checks status), not only hidden
in the UI. This was the open question at the end of Phase 2, resolved as a toggle rather than
picking one workflow for everyone.

## ADR-017 Supplier ledger mirrors the stock ledger pattern — Accepted (Phase 3)
`SupplierLedgerEntry` is append-only (same DB trigger function as `audit_logs` and
`stock_movements`), each entry stores `previous_balance`/`new_balance`, and a cached
`SupplierBalance` is kept in step with it inside the same transaction as the event that changed it
(invoice, payment, return) — same shape as `StockBalance`/`StockMovement`. The balance is company-
wide per supplier, not per-branch (unlike stock, which is inherently location-bound); ledger entries
still carry a `branch_id` so purchasing activity can be filtered by branch in reports.

## ADR-018 A receipt posts through the same stock ledger as everything else — Accepted (Phase 3)
`receive_po()` calls `inventory.receive_stock()` per line — the exact function `stock.adjust` and
opening-stock entry use — so a purchase receipt is exactly as traceable as any other stock
movement (`movement_type="purchase_in"`, `reference_type="purchase_receipt"`) and creates a FIFO
batch the same way. No separate "purchase costing" code path exists to drift out of sync with the
ledger.

## ADR-019 Pricing: tax-exclusive, order discount spread for correct per-line tax — Accepted (Phase 4)
Item prices are entered TAX-EXCLUSIVE; tax is calculated on top at checkout using the item's own
`tax_rate_pct` if set, else `settings.tax.rate_pct`. This was the open question carried since
Phase 1 (asked three times, never answered) and is now built: changing it means changing how
`pos.compute_totals()` derives `taxable_base` per line, not a schema change. Order-level discount
is computed after line-level discounts, then spread across lines with `money.allocate()` (weighted
by each line's post-line-discount amount) before tax is calculated per line — otherwise an order
discount would either apply the wrong tax rate or require picking one rate for the whole order.
Service charge (a flat % setting) applies to the discounted subtotal; whether it is itself taxable,
and whether it applies outside dine-in, are both settings.

## ADR-020 Selling an item with no recipe deducts the item itself — Accepted (Phase 4)
`pos.complete_sale()` looks up a `Recipe` for the sold item; if one exists it consumes the recipe's
ingredients (as Phase 2/3 already do), and if not, it consumes the sold item's own stock directly
via FIFO. This lets a bottled drink or packaged snack (no BOM, just resold as-is) and a cooked dish
(full recipe) both go through the same `complete_sale()` path with no special-casing by item type.

## ADR-021 One open order per table, enforced at the database level — Accepted (Phase 4)
A partial unique index (`table_id WHERE status = 'open'`) prevents two open orders from ever
referencing the same table, even under concurrent requests; the service-level "is this table
available" check is a good error message, not the actual guarantee. The same partial index is
declared in the SQLAlchemy model (with `postgresql_where`) so `flask db migrate` sees no drift
against a table created by raw SQL in the migration.

## ADR-022 Cash payments can require an open register; cards/etc. never do — Accepted (Phase 4)
`settings.pos.cash_requires_open_session` (on by default). Only one cash payment line is allowed
per sale (a POS transaction has one till drawer); change is only given when a cash payment exists.
Every cash movement — sale, cash in/out, opening float, closing count — posts to the same
append-only `cash_movements` ledger, mirroring `stock_movements` and `supplier_ledger_entries`.

## ADR-023 Live kitchen updates: Server-Sent Events, not WebSockets — Accepted (Phase 5)
The kitchen display updates live via SSE (`app/core/events.py`): a small in-process pub/sub where
each open display subscribes with a bounded queue, and `/kitchen/stream` blocks reading from it.
This was chosen over WebSockets specifically because it fits the existing stack: Flask + waitress
(a synchronous WSGI server) can serve SSE as an ordinary streamed HTTP response, whereas WebSockets
need a different server (or an extension like Flask-SocketIO with its own event loop), which is a
bigger change than this feature warrants for a single-location desktop deployment. The pub/sub is
**process-local**: events published in one process are not seen by another. That is fine for the
desktop app (one server process), but a clustered/multi-process deployment would need a shared
broker (e.g. Redis pub/sub) instead — noted here rather than built, since it is not needed yet.
Each display holds one open connection and one server thread for as long as it is open, so
`waitress`'s thread pool must have enough threads for the number of simultaneously open kitchen
displays plus ordinary request traffic; the desktop entry point does not currently raise the
default thread count, which is fine for one or two displays and worth revisiting if more are used.

## ADR-024 Firing groups by station; unassigned items still get a ticket — Accepted (Phase 5)
Sending an order to the kitchen creates one `KitchenTicket` per distinct station among its
not-yet-fired lines, so the grill only ever sees grill tickets. Items with no station assigned
(`station_id IS NULL`) still get a ticket — shown as "General" on the board — rather than being
silently skipped, since a restaurant that hasn't set up stations yet should still see everything
it needs to cook. Firing is idempotent per line (`OrderLine.is_fired`): firing again only sends
whatever is new, so a waiter can add a dessert after the mains were already sent without resending
them. `settings.kitchen.auto_fire` (off by default) sends each line the moment it's added instead
of waiting for an explicit "Fire to kitchen".

## ADR-025 Ticket status moves forward only; voiding cancels what's still open — Accepted (Phase 5)
`queued -> preparing -> ready -> served`, enforced in `kitchen.advance()`; a closed ticket
(`served`/`cancelled`) cannot be reopened, and a step cannot be skipped. `pos.void_order()` calls
`kitchen.cancel_tickets_for_order()`, which cancels any ticket not already `served` (a served
ticket represents food that already went out and stays in history) — the same "closed doesn't mean
untouched" distinction the append-only ledgers use elsewhere in this system, just without a DB
trigger, since a ticket is operational state, not a financial or audit record.

## ADR-026 Returns: configurable default, per-line choice, recipe items write off only — Accepted (Phase 6)
`settings.returns.restock_by_default` (off by default) sets the initial state of the "back to
stock" checkbox on each refund line; staff can override it per line, per return. An item made
from a recipe can never be restocked (see ADR-027) — only written off. This was the open question
carried since Phase 2; resolved as "configurable, not forced," per the request to keep it
changeable rather than opinionated.

## ADR-027 Why recipe-based items can't be restocked — Accepted (Phase 6)
Selling a recipe-based item (a cooked dish) consumes its INGREDIENTS, not the dish itself — a
burger was never a stocked thing to put back. Reversing that precisely would mean replaying every
ingredient consumption the sale triggered (potentially several, across sub-recipes) in reverse,
which is real but materially bigger scope than this phase's refund flow. `refunds.can_restock()`
only offers restocking for items that (a) are not produced by a recipe and (b) track batches
themselves — e.g. a bottled drink resold as-is. A refunded recipe-based line is always written
off; nothing points at this as a future gap because reversing a multi-ingredient consumption
accurately (including FIFO layer choice) is exactly the kind of thing worth its own phase if ever
requested, not a quick addition here.

## ADR-028 Refunds price from the ORIGINAL sale's snapshot, never a live recalculation — Accepted (Phase 6)
`complete_sale()` now persists each line's final net amount, tax amount and actual COGS onto the
`OrderLine` itself at the moment of sale. Every refund calculation reads those numbers, not
`pos.compute_totals()` run again — because tax rates, item prices or discount settings can change
between the sale and a refund weeks later, and a refund must match what the receipt actually said,
not what today's settings would produce. `OrderLine.refunded_quantity` accumulates across
multiple partial refunds of the same line so double-refunding is blocked at the model level
(`CHECK refunded_quantity <= quantity`), not just by the service's own arithmetic.

## ADR-029 Customer credit and loyalty mirror the existing ledger pattern — Accepted (Phase 6)
`CustomerLedgerEntry`/`CustomerBalance` and `LoyaltyTransaction` are the same shape as
`SupplierLedgerEntry` (Phase 3) and `StockMovement` (Phase 2): append-only, DB-trigger-enforced,
with a cached balance kept in step inside the same transaction as the event that changed it. A
credit sale requires both a customer on the order and the `customers.credit` permission (already
in the Phase 1 catalogue — "Sell on credit and record customer payments" — so no new permission
was needed). Loyalty points are earned on the pre-redemption total (so redeeming points on a visit
doesn't reduce what's earned on that same visit) and clawed back proportionally on a refund, capped
at what the customer currently has, so a return can never push their balance negative.

## ADR-030 Table merge and split only work before anything is fired — Accepted (Phase 6)
Once a `KitchenTicket` exists for an order, its lines are already in front of the kitchen; moving
them to a different order afterward would leave the ticket pointing at the wrong bill with no
clean way to reconcile the two. `merge_orders()` and `split_order()` both refuse if any involved
line has `is_fired = True`. This is the scope trim flagged before starting the phase: a real
limitation, not a bug, and the natural next step (if ever needed) would be letting a fired
ticket's `order_id` move with its lines — deliberately not built here.

## ADR-031 Reservations are a day-filtered list, not a calendar grid — Accepted (Phase 6)
`/pos/reservations/?date=YYYY-MM-DD` filters to one day at a time, consistent with every other
list screen in the app (same pagination/filter pattern as orders, audit log, etc.) rather than a
custom calendar-grid widget. This was the second scope trim flagged before starting the phase.
Seating a reservation calls the exact same `pos.start_order()` every walk-in uses (defaulting to
the reservation's branch's first active location when none is specified), so a seated reservation
is just an ordinary dine-in order with a `Reservation` row pointing at it — no parallel order path.

## ADR-032 The P&L is an aggregation, not a ledger — Accepted (Phase 7)
Profit and loss is computed live from invoices, refunds, refund lines and expenses
(`app/services/reporting.py`); there is no separate profit table to drift out of sync with the
transactions, which is the spec's own exit test ("profit reconciles to the underlying
transactions"). Net sales = invoice totals - refunds. COGS = invoice COGS - the cost of refunded
items that were restocked (they are back in sellable stock, so no longer a cost). Net profit =
gross profit - expenses. Discounts and tax are shown informationally: invoice totals are already
net of discount, so subtracting them again would double-count.

## ADR-033 Cash expenses use whichever register is open at the branch — Accepted (Phase 7)
A cash expense debits the open cash-register session at the branch (first active location found);
with no session open, it is still recorded, just without a till link. With several drawers open at
once the choice is arbitrary — most restaurants run one; a location picker is the natural refinement.

## ADR-034 Dates cross the web boundary through one parser — Accepted (Phase 7)
`app.core.dates.as_date()` converts ISO strings to dates; blank or garbage becomes "no filter"
instead of an error. It exists because query-string and form dates were reaching SQL as raw
strings, which PostgreSQL rejects against DATE columns (a 500). It is applied inside the service
functions, so every caller is covered rather than each view remembering to convert.

## ADR-035 One report registry, one renderer, one exporter — Accepted (Phase 8)
Every report is a registered function `(actor, Filters) -> rows` plus column metadata
(`app/services/report_defs.py`). The web layer renders, searches, sorts, paginates and exports ANY of
them identically (HTML, print, CSV, Excel, PDF via `report_export.py`), so adding a report never means
writing export code, and a report cannot forget branch scoping or the permission check. Reports are
live aggregations over the transactional tables (no summary tables to drift), and tests reconcile
them to invoices, the P&L and the stock ledger.
Honest limitation: aggregate reports are small, but ledger-style reports (stock movements, supplier
and customer ledgers) load every row in the filtered date range and paginate in memory. That is fine
for a restaurant's normal date ranges; a very long range on a very busy branch should move that
pagination into SQL (LIMIT/OFFSET), which the registry shape makes a contained change.

## ADR-036 Branch filters can only narrow access, never widen it — Accepted (Phase 8, bug fix)
`reporting._branch_filter` used to return `column == branch_id` on its own whenever a branch was
requested, so a user could read another branch's figures by putting its id in the query string. It
now ALWAYS applies the caller's allowed-branch restriction and lets an explicit branch only narrow
it. This affected the Phase 7 P&L, daily-closing and employee-sales pages as well as everything
built on them; a regression test covers all of those plus the dashboard.

## ADR-037 Permissions for reports — Accepted (Phase 8)
`reports.view` opens operational reports; `reports.financial` (sensitive) is additionally required for
profit, gross margin, food cost, revenue, tax and stock valuation; `reports.export` is a SEPARATE
permission to download or print-to-file, and does not grant access to financial reports. The
dashboard hides profit, expense, margin, food-cost, purchase and supplier-balance cards from users
without `reports.financial`, instead of showing them and relying on the report links being blocked.

## ADR-038 Exports are safe to open in a spreadsheet — Accepted (Phase 8)
CSV is written with a UTF-8 byte-order mark so Excel opens it correctly, and Excel/CSV cells that
begin with `=`, `+`, `-` or `@` are prefixed with an apostrophe, so text a user typed into a name or
note can never execute as a spreadsheet formula. Excel exports keep real numbers and dates (not
text), with a totals row, so they can be summed and pivoted.

## ADR-039 What the employee / order-type / payment-method / product filters mean — Accepted (Phase 8)
- "Employee" on a sales report means the person who rang up the order (`Order.server_id`); on stock,
  expense, attendance and shift reports it means who recorded the entry or which employee record is
  linked to that user. A refund follows its original invoice, so filtering by order type or employee
  moves the refund with the sale it reverses and never leaves it behind.
- "Payment method" matches invoices that received at least one payment of that method (a split
  payment appears under each method it used), and the payment-method report itself lists only that
  method's payments.
- On the dashboard, any sales-side filter makes expenses, purchases and net profit show "—" instead
  of a number, because they belong to the whole business; mixing a filtered sales figure with an
  unfiltered expense total would produce a profit that means nothing.
- Category/product filters switch the dashboard to order-line figures. Those amounts exclude tax
  (tax is stored per line), so the page says so, and the daily trend then shows sales only.
- The Profit by day report deliberately takes no sales-side filters, for the same reason.

## ADR-040 The QR menu is a public surface, so it is built to assume hostile input — Accepted (Phase 9)
Customer pages (`/m/...`) need no sign-in, so nothing there is trusted:
- A table is identified only by a 192-bit random token (`qr_token`). Every failure (switched off,
  unknown, malformed, inactive table or branch) is the same plain 404, so a visitor learns nothing.
  Tokens are validated against the exact character set and length we generate BEFORE touching the
  database (a NUL byte in `/m/%00` used to make PostgreSQL raise a 500).
- The customer never supplies a price. Quantities (1..max), distinct items, field count and note
  length are bounded server-side; items must be published (`menu_visible`), active, priced and not
  sold out; modifiers must belong to that item. Publishing is OPT-IN per item.
- Abuse limits: attempts per table and per address, a cap on waiting orders per table, and repeated
  failed code lookups block the address. Limits count attempts, so a bad order still uses allowance.
- Pages are `Cache-Control: no-store` with `Referrer-Policy: no-referrer` (the token is in the URL),
  and CSRF protection still applies to anonymous POSTs. A customer can only open an order through
  their own table's code plus the order's own random id.
- Audit entries for customer actions are recorded under the username `qr-guest`.
Known limits, stated plainly: anyone who can see or photograph a table's code can order from that
table (inherent to QR ordering; approval-by-default, the pending cap, rate limits and "New code"
are the mitigations); limiters are per-process memory keyed on IP, so guests sharing one NAT/proxy
address share an allowance; traffic is plain HTTP until Phase 10 adds TLS guidance.

## ADR-041 A QR order is a request until staff accept it — Accepted (Phase 9)
A customer's submission is stored as a `QrOrder` (+ lines with a display snapshot of the prices they
saw). It becomes a real `Order` only on acceptance, via the same `add_line()` and kitchen firing the
till uses, so pricing, modifiers, tax and stock behave identically and nothing is duplicated. If a
price changed meanwhile, the inbox warns staff and the order is charged at today's price. With
`qr.require_approval` off, the same acceptance runs immediately and is attributed to no user. The order
is opened by a small QR-specific path (not `start_order`) because that function filters by the
ACTING user's branches, which an anonymous visitor does not have. QR orders land on the table's
existing open bill if there is one, otherwise a new dine-in order served from the branch's kitchen
location (first active location if it has no kitchen).

## ADR-042 Locked rows must be re-read with populate_existing — Accepted (Phase 9, bug fix)
Accept/Reject/Cancel lock the QR order row (`SELECT ... FOR UPDATE OF qr_orders`, scoped so the join to
the table isn't locked). The first version still let two staff accept the same order at once: the
request had already loaded the order as "pending", and SQLAlchemy does not overwrite an already-loaded
object with the fresher locked read unless told to. `_locked()` now uses `populate_existing`, a
deterministic regression test reproduces the stale state, and a live three-round concurrent test
confirmed exactly one acceptance each time. Any future "lock, then check status" code must do the same.

## Open questions (needed before the phase noted)
| Question | Needed by |
|---|---|
| Returned food: back to stock or written off (per-return choice)? | Phase 6 |
| Operational P&L only, or a full double-entry chart of accounts? | Phase 7 |
| Must the POS work offline (server unreachable)? | Before Phase 4 |
| Printers: thermal ESC/POS, USB or network? Barcode scanners? Cash drawer? | Phase 4 |
| Semi-finished goods: production batches or just recipe sub-components? | Phase 2 |
