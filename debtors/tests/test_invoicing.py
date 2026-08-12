"""Invoicing across a database boundary.

The ordinary cases matter less here than the awkward ones. An invoice lives in this
database and its stock lives in another, so the interesting tests are the ones about
the gap between the two: what a customer owes while an invoice is half-done, what
happens when the link drops mid-issue, and what a retry must and must not do.
"""

from decimal import Decimal

import pytest

from debtors.enums import InvoiceStatus
from debtors.models import Invoice, InvoiceLine
from debtors.services import invoicing
from debtors.services import ledger
from debtors.services.invoicing import DebtorError
from stocklink.base import StockError, StockUnavailable

D = Decimal
pytestmark = pytest.mark.django_db


def _lines(qty="2", price=None):
    return [{"product_id": 1, "quantity": qty, "unit_price": price, "pack_id": None}]


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------
def test_raising_an_invoice_issues_the_stock_and_debits_the_account(customer, stock):
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)

    assert invoice.status == InvoiceStatus.ISSUED
    assert invoice.stock_reference.startswith("SALE-")
    assert invoice.gross_total == D("230.00")        # 2 × 100 + 15%
    assert invoice.excl_total == D("200.00")
    assert ledger.balance(customer.id) == D("230.00")


def test_the_cost_comes_back_from_the_stock_system(customer, stock):
    """Profitability cannot join to Consumption across databases, so the COGS is
    copied from what the stock system reported when it moved the goods."""
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)
    assert invoice.cost_total == D("20.00")          # 2 × 10.00
    assert invoice.lines.first().unit_cost == D("10")
    assert invoice.profit == D("180.00")


def test_an_unpriced_line_is_quoted_from_the_customers_level(customer, stock):
    """Never computed locally — the level's rule lives in the stock system."""
    customer.price_level_id = 2                      # Wholesale, 15% off
    customer.save(update_fields=["price_level_id"])

    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price=None), location_id=4, gateway=stock)

    line = invoice.lines.get()
    assert line.unit_price == D("63.96")             # 75.25 less 15%


def test_the_line_snapshots_what_it_needs_to_print(customer, stock):
    """The stock database is somewhere else; the document has to stand alone."""
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="10"), location_id=4, gateway=stock)
    line = invoice.lines.get()
    assert line.stock_product_id == 1                # Stock AI's ACTUAL id, not re-keyed
    assert line.sku == "BV-008"
    assert line.description == "House Merlot 750 ml"
    assert line.unit_label == "ml"


def test_the_due_date_is_stamped_from_the_terms_at_capture(customer, stock):
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="10"), location_id=4, gateway=stock)
    assert (invoice.due_date - invoice.invoice_date.date()).days == 30

    customer.payment_terms_days = 60                 # re-negotiated later
    customer.save(update_fields=["payment_terms_days"])
    invoice.refresh_from_db()
    assert (invoice.due_date - invoice.invoice_date.date()).days == 30


# ---------------------------------------------------------------------------
# The gap between the two databases
# ---------------------------------------------------------------------------
def test_an_invoice_awaiting_stock_is_not_on_the_ledger(customer, stock):
    """The customer does not owe it yet — the goods have not left.

    This is the whole reason InvoiceStatus exists. If a PENDING_STOCK invoice counted,
    a dropped connection would silently invent debt.
    """
    stock.fail_with = StockUnavailable("connection reset")
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)

    assert invoice.status == InvoiceStatus.PENDING_STOCK
    assert ledger.balance(customer.id) == D("0")
    assert ledger.entries([customer.id]) == []


def test_a_refused_issue_is_marked_failed_with_the_reason(customer, stock):
    """A closed period, say. A person has to fix the cause, so they must see it."""
    stock.fail_with = StockError("That period is closed.")
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)

    assert invoice.status == InvoiceStatus.FAILED
    assert "period is closed" in invoice.stock_error
    assert ledger.balance(customer.id) == D("0")


def test_the_invoice_survives_the_failure_so_it_can_be_finished(customer, stock):
    """Written first, deliberately. The alternative — stock moved, invoice lost — is
    the one outcome with no trace and nothing to reconcile against."""
    stock.fail_with = StockUnavailable("timeout")
    invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)

    assert Invoice.objects.count() == 1
    assert InvoiceLine.objects.count() == 1
    assert [i.invoice_number for i in ledger.unissued()] == ["INV-00001"]


def test_retrying_finishes_the_job(customer, stock):
    stock.fail_with = StockUnavailable("timeout")
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)
    assert invoice.status == InvoiceStatus.PENDING_STOCK

    result = invoicing.retry_unissued(gateway=stock)          # link is back

    assert result == {"issued": 1, "still_unissued": 0}
    invoice.refresh_from_db()
    assert invoice.status == InvoiceStatus.ISSUED
    assert ledger.balance(customer.id) == D("230.00")


def test_a_retry_reuses_the_key_so_stock_never_moves_twice(customer, stock):
    """The failure mode this design exists to prevent.

    A timeout tells us nothing — the stock may well have moved. Retrying with the same
    key replays rather than issuing again, so an invoice can never deduct twice.
    """
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)
    original_key = invoice.issue_key

    # Pretend we never saw the response and drive it through again.
    Invoice.objects.filter(id=invoice.id).update(status=InvoiceStatus.PENDING_STOCK)
    invoice.refresh_from_db()
    invoicing.issue_stock_for(invoice, gateway=stock)

    assert invoice.issue_key == original_key
    assert len([c for c in stock.calls if c[0] == "issue"]) == 1     # issued ONCE
    invoice.refresh_from_db()
    assert invoice.status == InvoiceStatus.ISSUED


def test_issuing_an_already_issued_invoice_is_a_no_op(customer, stock):
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)
    again = invoicing.issue_stock_for(invoice, gateway=stock)
    assert again.status == InvoiceStatus.ISSUED
    assert len([c for c in stock.calls if c[0] == "issue"]) == 1


# ---------------------------------------------------------------------------
# Credit control — ours now
# ---------------------------------------------------------------------------
def test_an_account_on_hold_cannot_be_invoiced(customer, stock):
    customer.on_hold = True
    customer.save(update_fields=["on_hold"])
    with pytest.raises(DebtorError, match="on hold"):
        invoicing.create_invoice(
            customer.id, lines=_lines(price="10"), location_id=4, gateway=stock)
    assert not Invoice.objects.exists()


def test_the_credit_limit_counts_the_invoice_being_raised(customer, stock):
    """It is checked BEFORE issuing, and a pending invoice isn't on the ledger — so
    unlike the in-repo version the new invoice's value has to be passed in explicitly,
    or every first invoice would sail past any limit."""
    customer.credit_limit = D("200.00")
    customer.save(update_fields=["credit_limit"])

    with pytest.raises(DebtorError, match="credit limit"):
        invoicing.create_invoice(
            customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)

    assert not Invoice.objects.exists()
    assert stock.calls == []                     # and no stock was touched


def test_nothing_is_written_when_the_limit_refuses(customer, stock):
    customer.credit_limit = D("50.00")
    customer.save(update_fields=["credit_limit"])
    with pytest.raises(DebtorError):
        invoicing.create_invoice(
            customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)
    assert not Invoice.objects.exists()
    assert not InvoiceLine.objects.exists()


# ---------------------------------------------------------------------------
# Cancelling
# ---------------------------------------------------------------------------
def test_an_unissued_invoice_can_be_cancelled(customer, stock):
    stock.fail_with = StockError("nope")
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)
    invoicing.cancel_invoice(invoice.id, by="tester", reason="keyed twice")
    invoice.refresh_from_db()
    assert invoice.is_cancelled
    assert list(ledger.unissued()) == []


def test_an_issued_invoice_must_be_credited_not_cancelled(customer, stock):
    """The goods are out. Cancelling would leave stock gone with no document."""
    invoice = invoicing.create_invoice(
        customer.id, lines=_lines(price="100.00"), location_id=4, gateway=stock)
    with pytest.raises(DebtorError, match="credit note"):
        invoicing.cancel_invoice(invoice.id, by="tester")


# ---------------------------------------------------------------------------
# Receipts and credit notes
# ---------------------------------------------------------------------------
def test_a_receipt_needs_no_stock_system_at_all(customer):
    """Deliberate: a customer paying is not contingent on anything stock knows, so
    taking money keeps working when the link is down."""
    receipt = invoicing.create_receipt(customer.id, "115.00", by="tester")
    assert receipt.receipt_number == "REC-00001"
    assert ledger.balance(customer.id) == D("-115.00")     # in credit


def test_a_financial_credit_note_needs_no_stock_system_either(customer):
    from debtors.enums import CustomerCreditKind

    invoicing.create_credit_note(
        customer.id, kind=CustomerCreditKind.FINANCIAL, amount="20.00",
        reason="price adjustment", by="tester")
    assert ledger.balance(customer.id) == D("-20.00")


def test_a_return_puts_the_goods_back_and_credits_the_account(customer, stock):
    from debtors.enums import CustomerCreditKind

    invoicing.create_invoice(
        customer.id, lines=_lines(qty="5", price="100.00"), location_id=4, gateway=stock)
    note = invoicing.create_credit_note(
        customer.id, kind=CustomerCreditKind.RETURN_TO_STOCK,
        lines=_lines(qty="2", price="100.00"), location_id=4, gateway=stock)

    assert note.amount == D("230.00")                  # 2 × 100 + 15%
    assert note.stock_returned_utc is not None
    assert len([c for c in stock.calls if c[0] == "return"]) == 1
    assert ledger.balance(customer.id) == D("345.00")  # 575 invoiced less 230 credited


def test_a_return_still_credits_the_account_when_stock_is_unreachable(customer, stock):
    """The customer is owed the money whether or not the warehouse has booked the goods
    back in. Only the stock side is left outstanding, and it is recorded."""
    from debtors.enums import CustomerCreditKind

    invoicing.create_invoice(
        customer.id, lines=_lines(qty="5", price="100.00"), location_id=4, gateway=stock)
    stock.fail_with = StockUnavailable("timeout")
    note = invoicing.create_credit_note(
        customer.id, kind=CustomerCreditKind.RETURN_TO_STOCK,
        lines=_lines(qty="2", price="100.00"), location_id=4, gateway=stock)

    assert note.stock_returned_utc is None
    assert "timeout" in note.stock_error
    assert ledger.balance(customer.id) == D("345.00")  # credited regardless
