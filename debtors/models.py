"""The debtors (accounts receivable) domain — standalone.

Ported from `Stock_AI_Python/debtors/models.py`. One structural change runs through
all of it: **every foreign key into the stock database becomes an id plus a snapshot.**

    inventory.Product   →  stock_product_id  + sku / description / unit_label
    inventory.Location  →  stock_location_id + location_name
    inventory.PriceLevel→  price_level_id    + price_level_name
    inventory.Sale      →  stock_sale_id     + stock_reference (the sale NUMBER)

Two rules govern that, and both come from the destination being a **centralized
database** (owner, 2026-08-12), not this separate one:

1. **The id is Stock AI's actual id, never re-keyed.** At the merge, `stock_product_id`
   becomes a real foreign key with a one-line migration. Re-keying would mean rewriting
   every historical invoice line, and there is no safe way to do that.
2. **The snapshot is not a substitute for the id.** It is the document-of-record
   guarantee — an invoice must print the same forever, even if the product is renamed
   or deleted. It stays after the merge for exactly that reason, which is why
   `InvoiceLine.description` already worked this way before the split.

Ids are stored as plain integers with **no database-level constraint**, because the
table they point at is in another database. That is the honest cost of the separate
phase: nothing stops a stale id, so the snapshot is what keeps the document readable.

Decimal precision matches Stock AI's exactly — quantities 18,3; money 18,2; unit price
and cost 18,4; tax rate 5,2. They have to line up at the merge.
"""

from decimal import Decimal

from django.db import models
from django.utils import timezone

from accounts.tenancy import TeamOwned

from .enums import (
    CustomerCreditKind, InvoiceOrigin, InvoiceStatus, ReceiptMethod,
)

QTY = dict(max_digits=18, decimal_places=3)
MONEY = dict(max_digits=18, decimal_places=2)
COST4 = dict(max_digits=18, decimal_places=4)
TAX = dict(max_digits=5, decimal_places=2)
Z = Decimal("0")


# ----------------------------------------------------------------------------
# The account
# ----------------------------------------------------------------------------
class Customer(TeamOwned):
    """An account customer — a debtor.

    `price_level_id` points at a `PriceLevel` in Stock AI (prices are catalog data and
    stayed there). It is an integer, not a foreign key, and `price_level_name` is
    carried alongside so the customer list and statements can show the tier without a
    round trip on every row.
    """
    code = models.CharField(max_length=50, blank=True, null=True)
    name = models.CharField(max_length=200, db_index=True)
    contact_name = models.CharField(max_length=150, blank=True, null=True)
    email = models.EmailField(max_length=200, blank=True, null=True)   # statements go here
    phone = models.CharField(max_length=50, blank=True, null=True)
    mobile = models.CharField(max_length=50, blank=True, null=True)
    fax = models.CharField(max_length=50, blank=True, null=True)
    address = models.CharField(max_length=500, blank=True, null=True)
    postal_address = models.CharField(max_length=500, blank=True, null=True)
    delivery_address = models.CharField(max_length=500, blank=True, null=True)
    vat_number = models.CharField(max_length=50, blank=True, null=True)
    gl_account = models.CharField(max_length=50, blank=True, null=True)
    # → inventory.PriceLevel. Null means "price like a cash sale", i.e. the default level.
    price_level_id = models.IntegerField(null=True, blank=True)
    price_level_name = models.CharField(max_length=100, blank=True, null=True)
    payment_terms_days = models.IntegerField(default=30)
    credit_limit = models.DecimalField(default=Z, **MONEY)   # 0 = no limit enforced
    # Stops new credit sales without deactivating the account (an over-limit or
    # bad-payer hold); the balance and statements keep working.
    on_hold = models.BooleanField(default=False)
    notes = models.CharField(max_length=1000, blank=True, null=True)
    image_bytes = models.BinaryField(null=True, blank=True, editable=False)
    image_content_type = models.CharField(max_length=100, blank=True, null=True)
    is_active = models.BooleanField(default=True)
    created_utc = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["team", "code"], condition=~models.Q(code=None),
                name="uq_customer_team_code")
        ]

    def __str__(self):
        return self.name


# ----------------------------------------------------------------------------
# Invoices — the only thing that DEBITS an account
# ----------------------------------------------------------------------------
class Invoice(TeamOwned):
    """A tax invoice. Debits the customer's account with the GROSS.

    **Only an ISSUED invoice reaches the ledger.** An invoice is written here first and
    the stock is issued in Stock AI afterwards, so between the two it exists but the
    customer does not owe it yet — see `InvoiceStatus`. `services.ledger.entries`
    filters on `status=ISSUED`, exactly as it filters cancelled invoices.

    Everything that could later re-price or re-date history is snapshotted at capture —
    the due date, the price level, the tax convention, each line's tax rate — so a
    correction is a credit note, never an edit.
    """
    invoice_number = models.CharField(max_length=32)
    customer = models.ForeignKey(
        Customer, on_delete=models.PROTECT, related_name="invoices")
    origin = models.IntegerField(choices=InvoiceOrigin.choices, default=InvoiceOrigin.SALE)
    status = models.IntegerField(
        choices=InvoiceStatus.choices, default=InvoiceStatus.PENDING_STOCK, db_index=True)

    # --- the link to Stock AI -------------------------------------------------
    # Generated here, sent with the issue request, and the reason a retry after a
    # timeout cannot issue the stock twice. Unique so a double-submit can't either.
    issue_key = models.CharField(max_length=64, unique=True, null=True, blank=True)
    # Filled once the stock is confirmed issued. `stock_reference` is the sale NUMBER,
    # not the id — numbers are stable across databases and ids are not, which matters
    # at the merge and matters more if this book is ever restored on its own.
    stock_sale_id = models.IntegerField(null=True, blank=True)
    stock_reference = models.CharField(max_length=64, blank=True, null=True)
    stock_issued_utc = models.DateTimeField(null=True, blank=True)
    # Why the last issue attempt failed, for the operator who has to fix it.
    stock_error = models.CharField(max_length=500, blank=True, null=True)

    # --- where it was sold from (→ inventory.Location) ------------------------
    stock_location_id = models.IntegerField(null=True, blank=True)
    location_name = models.CharField(max_length=200, blank=True, null=True)
    stock_branch_id = models.IntegerField(null=True, blank=True)     # resolves tax rates
    branch_name = models.CharField(max_length=200, blank=True, null=True)

    # --- the tier the lines were actually priced on (→ inventory.PriceLevel) ---
    price_level_id = models.IntegerField(null=True, blank=True)
    price_level_name = models.CharField(max_length=100, blank=True, null=True)

    invoice_date = models.DateTimeField(default=timezone.now)
    due_date = models.DateField(null=True, blank=True)
    reference = models.CharField(max_length=100, blank=True, null=True)
    customer_order_ref = models.CharField(max_length=100, blank=True, null=True)
    # The capture convention at the moment it was raised — a client setting that can be
    # changed, and flipping it must not restate what a customer was already billed.
    prices_include_tax = models.BooleanField(default=False)

    # Stamped totals. `gross_total` is what the account is debited and what the customer
    # pays; `excl_total` is what revenue and GP use.
    excl_total = models.DecimalField(default=Z, **MONEY)
    tax_total = models.DecimalField(default=Z, **MONEY)
    gross_total = models.DecimalField(default=Z, **MONEY)
    # Cost of what was issued, as reported by Stock AI when it moved the stock. Copied
    # here because profitability cannot join to `Consumption` across a database
    # boundary — and because it is the cost AT THE TIME, which is what GP wants anyway.
    cost_total = models.DecimalField(default=Z, **MONEY)

    notes = models.CharField(max_length=1000, blank=True, null=True)
    created_by = models.CharField(max_length=256, blank=True, null=True)
    created_utc = models.DateTimeField(default=timezone.now)
    cancelled_utc = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.CharField(max_length=256, blank=True, null=True)
    cancellation_reason = models.CharField(max_length=500, blank=True, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "invoice_number"], name="uq_invoice_team_number")
        ]
        ordering = ["-invoice_date", "-id"]
        indexes = [
            # The ledger's hot path: every entry/balance/ageing query filters a set of
            # customers, by status, up to a date.
            models.Index(fields=["customer", "status", "invoice_date"],
                         name="ix_invoice_cust_status"),
        ]

    def __str__(self):
        return self.invoice_number

    @property
    def is_cancelled(self):
        return self.cancelled_utc is not None

    @property
    def is_issued(self):
        return self.status == InvoiceStatus.ISSUED

    @property
    def on_the_ledger(self):
        """Does the customer actually owe this? The ledger's exact test."""
        return self.is_issued and not self.is_cancelled

    @property
    def needs_attention(self):
        """Written, but the stock never confirmed — someone has to finish it."""
        return self.status in (InvoiceStatus.PENDING_STOCK, InvoiceStatus.FAILED) \
            and not self.is_cancelled

    @property
    def profit(self):
        return self.excl_total - self.cost_total


class InvoiceLine(models.Model):
    """One billed line.

    `unit_price` is per BASE unit in the invoice's own tax convention. `tax_rate` is the
    effective rate at capture, snapshotted so the VAT on a tax invoice can never move.

    `stock_product_id` is Stock AI's product id — never re-keyed (see the module
    docstring). `description`, `sku` and `unit_label` are the snapshot that keeps the
    document readable when the catalog moves on.
    """
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    stock_product_id = models.IntegerField(null=True, blank=True)
    sku = models.CharField(max_length=100, blank=True, null=True)
    description = models.CharField(max_length=300, blank=True, null=True)
    unit_label = models.CharField(max_length=50, blank=True, null=True)

    quantity = models.DecimalField(default=Z, **QTY)          # base units
    unit_price = models.DecimalField(default=Z, **COST4)      # per base unit
    tax_rate = models.DecimalField(default=Z, **TAX)
    # The split for this line, stamped with the same rounding the totals were summed
    # from, so the document's lines always add up to its footer.
    excl_amount = models.DecimalField(default=Z, **MONEY)
    tax_amount = models.DecimalField(default=Z, **MONEY)
    # What it cost us, from the stock issue. Zero until the invoice is ISSUED.
    unit_cost = models.DecimalField(default=Z, **COST4)

    # What was actually typed ("3 × Tray 24"), so the document can echo it back.
    stock_pack_id = models.IntegerField(null=True, blank=True)
    pack_size = models.DecimalField(default=Decimal("1"), **QTY)
    pack_quantity = models.DecimalField(default=Z, **QTY)
    pack_label = models.CharField(max_length=100, blank=True, null=True)

    @property
    def line_total(self):
        """The captured value of the line, in the invoice's own convention."""
        return self.quantity * self.unit_price

    @property
    def gross_amount(self):
        return self.excl_amount + self.tax_amount

    @property
    def cost(self):
        return self.quantity * self.unit_cost


# ----------------------------------------------------------------------------
# Receipts and credit notes — the two things that CREDIT an account
#
# The customer ledger is BALANCE-FORWARD: a receipt reduces what's owed without being
# allocated to particular invoices. There is deliberately no allocation table — ageing
# settles credits against the oldest debt when it runs (services/ledger.py), which keeps
# an accurate age analysis without asking anyone to match payments to invoices by hand.
# ----------------------------------------------------------------------------
class CustomerReceipt(TeamOwned):
    """Money in from a customer. Credits their account; never touches stock.

    The only document here with no link to Stock AI at all — which is why receipts keep
    working when the stock system is unreachable.
    """
    receipt_number = models.CharField(max_length=32)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="receipts")
    receipt_date = models.DateTimeField(default=timezone.now)
    amount = models.DecimalField(default=Z, **MONEY)
    method = models.IntegerField(choices=ReceiptMethod.choices, default=ReceiptMethod.EFT)
    reference = models.CharField(max_length=100, blank=True, null=True)   # EFT ref / cheque no
    notes = models.CharField(max_length=1000, blank=True, null=True)
    created_by = models.CharField(max_length=256, blank=True, null=True)
    created_utc = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "receipt_number"], name="uq_receipt_team_number")
        ]
        ordering = ["-receipt_date", "-id"]

    def __str__(self):
        return self.receipt_number


class CustomerCreditNote(TeamOwned):
    """Credit raised against a customer's account.

    RETURN_TO_STOCK puts the goods back through the stock ledger (via the gateway) and
    needs lines + a location; FINANCIAL is a pure account credit for a price correction
    or write-off and carries only an amount — and, like a receipt, works with the stock
    system unreachable.
    """
    credit_number = models.CharField(max_length=32)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="credit_notes")
    kind = models.IntegerField(
        choices=CustomerCreditKind.choices, default=CustomerCreditKind.RETURN_TO_STOCK)
    # Where returned goods land (→ inventory.Location). Required for RETURN_TO_STOCK.
    stock_location_id = models.IntegerField(null=True, blank=True)
    location_name = models.CharField(max_length=200, blank=True, null=True)
    stock_branch_id = models.IntegerField(null=True, blank=True)
    # What is being credited.
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, null=True, blank=True, related_name="credit_notes")
    # Idempotency for the return call, same contract as an invoice's issue.
    issue_key = models.CharField(max_length=64, unique=True, null=True, blank=True)
    stock_returned_utc = models.DateTimeField(null=True, blank=True)
    stock_error = models.CharField(max_length=500, blank=True, null=True)

    credit_date = models.DateTimeField(default=timezone.now)
    # The credit on the account. For RETURN_TO_STOCK it's the gross of the lines,
    # stamped on save so the ledger reads without re-totalling.
    amount = models.DecimalField(default=Z, **MONEY)
    excl_amount = models.DecimalField(default=Z, **MONEY)    # the revenue it reverses
    reason = models.CharField(max_length=500, blank=True, null=True)
    notes = models.CharField(max_length=1000, blank=True, null=True)
    created_by = models.CharField(max_length=256, blank=True, null=True)
    created_utc = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "credit_number"], name="uq_custcredit_team_number")
        ]
        ordering = ["-credit_date", "-id"]

    def __str__(self):
        return self.credit_number

    @property
    def returns_stock(self):
        return self.kind == CustomerCreditKind.RETURN_TO_STOCK

    @property
    def line_total(self):
        return sum((l.line_total for l in self.lines.all()), Z)


class CustomerCreditNoteLine(models.Model):
    """Goods coming back. Priced like an invoice line: `unit_price` is per BASE unit,
    in whatever tax convention the team captures prices in."""
    credit_note = models.ForeignKey(
        CustomerCreditNote, on_delete=models.CASCADE, related_name="lines")
    stock_product_id = models.IntegerField(null=True, blank=True)
    sku = models.CharField(max_length=100, blank=True, null=True)
    description = models.CharField(max_length=300, blank=True, null=True)
    unit_label = models.CharField(max_length=50, blank=True, null=True)
    # The invoice line being credited, when the operator picked one — it is what the
    # returned goods' original cost is read from.
    invoice_line = models.ForeignKey(
        InvoiceLine, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    quantity = models.DecimalField(default=Z, **QTY)
    unit_price = models.DecimalField(default=Z, **COST4)
    # The cost the goods go back on at — snapshotted so the credit's COGS reversal
    # matches what the sale actually consumed rather than today's average.
    unit_cost = models.DecimalField(default=Z, **COST4)
    excl_amount = models.DecimalField(default=Z, **MONEY)
    tax_amount = models.DecimalField(default=Z, **MONEY)
    tax_rate = models.DecimalField(default=Z, **TAX)

    stock_pack_id = models.IntegerField(null=True, blank=True)
    pack_size = models.DecimalField(default=Decimal("1"), **QTY)
    pack_quantity = models.DecimalField(default=Z, **QTY)
    pack_label = models.CharField(max_length=100, blank=True, null=True)

    @property
    def line_total(self):
        return self.quantity * self.unit_price

    @property
    def cost(self):
        return self.quantity * self.unit_cost
