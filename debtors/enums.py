"""Debtors enums.

The first four are carried over from Stock AI **with their integer values unchanged** —
they are stored, existing rows read them back, and the two schemas have to still agree
when the databases centralise. Never renumber.

`InvoiceStatus` is new here, and only exists because of the separate database. See its
docstring.
"""

from django.db import models


class CustomerCreditKind(models.IntegerChoices):
    """What a customer credit note actually does.

    RETURN_TO_STOCK puts the goods back through the stock ledger (via the gateway) AND
    credits the account; FINANCIAL only credits the account — a price correction, a
    settlement discount, a write-off — and never touches stock."""
    RETURN_TO_STOCK = 1, "Return to stock"
    FINANCIAL = 2, "Financial only"


class ReceiptMethod(models.IntegerChoices):
    CASH = 1, "Cash"
    EFT = 2, "EFT"
    CHEQUE = 3, "Cheque"
    CARD = 4, "Card"
    OTHER = 99, "Other"


class DebtorEntryType(models.IntegerChoices):
    """A row on the customer ledger. Invoices debit the account; receipts and credit
    notes credit it. Used for the statement and the age analysis."""
    INVOICE = 1, "Invoice"
    RECEIPT = 2, "Receipt"
    CREDIT_NOTE = 3, "Credit note"


class InvoiceOrigin(models.IntegerChoices):
    """Where an invoice came from — which side of the wall the operator was standing on."""
    SALE = 1, "Credit sale"
    DIRECT = 2, "Raised here"


class InvoiceStatus(models.IntegerChoices):
    """Where an invoice is in the two-phase issue.

    This exists **because the databases are separate**. An invoice is written here
    first, then the stock is issued over HTTP in Stock AI — two databases, so no shared
    transaction, so there is a window where the invoice exists and the stock movement
    may or may not. The status is what makes that window safe instead of corrupting:

        PENDING_STOCK  written; the stock call has not confirmed. NOT on the ledger —
                       the customer does not owe it yet. Retry with the same issue_key;
                       Stock AI's idempotency makes the retry a no-op if it did land.
        ISSUED         stock confirmed, `stock_reference` filled. ON the ledger.
        FAILED         Stock AI refused for a reason a person must fix (a closed period,
                       a deleted product). Still not on the ledger, still retryable —
                       but retrying before fixing the cause will just fail again.

    Once the databases centralise (`DirectStockGateway`) the whole sequence runs in one
    transaction again and everything lands ISSUED or not at all. Keep the status: it
    costs nothing, and it keeps the two gateways interchangeable.
    """
    PENDING_STOCK = 1, "Awaiting stock"
    ISSUED = 2, "Issued"
    FAILED = 3, "Stock refused"
