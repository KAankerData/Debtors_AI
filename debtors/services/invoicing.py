"""Raising the three documents that move a customer's account.

    invoice       DEBITS the account.  Always backed by a stock issue.
    receipt       CREDITS it.          Money in; never touches stock.
    credit note   CREDITS it.          Goods back, or a financial correction.

# The two-phase issue — read this before changing anything here

An invoice lives in THIS database; the stock movement lives in Stock AI's. Two
databases cannot share a transaction, so "write the invoice and move the stock" cannot
be made atomic. Pretending otherwise produces invoices with no stock, or stock with no
invoice, and no way to tell which happened.

So it is deliberately split, and the ORDER matters:

    1. write the invoice locally as PENDING_STOCK, with a generated issue_key   [COMMIT]
    2. ask Stock AI to issue the stock, with that key
    3. on success  → ISSUED, stamp the sale number and the COGS it reported
       on refusal  → FAILED  (a person must fix the cause, then retry)
       on timeout  → stays PENDING_STOCK (we do NOT know if the stock moved)

Step 1 must commit **before** step 2. If it did not, a crash after the HTTP call would
lose the invoice while the stock had already moved — the one outcome with no trace and
no way to reconcile. Writing first means the worst case is always "an invoice we can
see, that needs finishing", which `retry_issue` finishes.

**A PENDING_STOCK or FAILED invoice is not on the ledger** — the customer does not owe
it yet. `services.ledger` filters on ISSUED, and every balance, statement and age
analysis inherits that.

Retry is safe because `issue_key` is unique on Stock AI's side: replaying a key that
already landed returns the original sale instead of issuing again.

Once the databases centralise (`DirectStockGateway`), all of this collapses back into
one transaction and the middle state stops occurring. The code stays — it costs
nothing, and it is what keeps the two gateways interchangeable.
"""

import uuid
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

from core.numbering import next_number
from stocklink.base import StockError, StockUnavailable, get_gateway

from debtors.enums import (
    CustomerCreditKind, InvoiceOrigin, InvoiceStatus, ReceiptMethod,
)
from debtors.models import (
    Customer, CustomerCreditNote, CustomerCreditNoteLine, CustomerReceipt, Invoice,
    InvoiceLine,
)

Z = Decimal("0")
CENTS = Decimal("0.01")
HUNDRED = Decimal("100")


class DebtorError(Exception):
    """A refusal a user should see: no lines, a held account, over the limit."""


# ---------------------------------------------------------------------------
# Tax
# ---------------------------------------------------------------------------
def split_tax(amount, rate, include_tax):
    """Split a captured selling amount into (excl, tax) at `rate` percent.

    An inclusive amount has its tax backed OUT; an exclusive one has tax added on top.
    Both rounded to cents so an invoice's lines sum to its printed totals. Identical
    arithmetic to Stock AI's `pricing.split_tax` — the two must agree, because the same
    invoice can be priced here and reported there.
    """
    amount = Decimal(amount or 0)
    rate = Decimal(rate or 0)
    if rate <= 0:
        return amount.quantize(CENTS, ROUND_HALF_UP), Z
    if include_tax:
        excl = (amount * HUNDRED / (HUNDRED + rate)).quantize(CENTS, ROUND_HALF_UP)
        return excl, (amount - excl).quantize(CENTS, ROUND_HALF_UP)
    tax = (amount * rate / HUNDRED).quantize(CENTS, ROUND_HALF_UP)
    return amount.quantize(CENTS, ROUND_HALF_UP), tax


# ---------------------------------------------------------------------------
# Credit control — ours now
# ---------------------------------------------------------------------------
def credit_check(customer, additional=Z, *, as_at=None):
    """Can this customer take on `additional` more debt? → ``(ok, reason)``

    This moved here at the split. Stock AI has no customer table any more and no idea
    what anyone owes, so its API issues whatever it is asked to issue — the decision
    belongs to whoever owns the ledger, which is us.

    Unlike the in-repo version, `additional` MUST be passed: an invoice is checked
    before it is issued, and a PENDING_STOCK invoice is not on the ledger, so the
    balance does not yet include it.
    """
    from .ledger import balance

    if not customer.is_active:
        return False, f"{customer.name} is not an active account."
    if customer.on_hold:
        return False, f"{customer.name} is on hold — no new credit sales."
    limit = Decimal(customer.credit_limit or 0)
    if limit <= 0:
        return True, ""
    projected = balance(customer.id, as_at=as_at) + Decimal(additional or 0)
    if projected > limit:
        return False, (f"{customer.name} would be over their credit limit "
                       f"({projected:,.2f} against a limit of {limit:,.2f}).")
    return True, ""


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------
def create_invoice(customer_id, *, lines, location_id, invoice_date=None, reference=None,
                   customer_order_ref=None, notes=None, by=None, gateway=None):
    """Raise an invoice and issue its stock.

    Deliberately NOT wrapped in a single `atomic` — see the module docstring. The draft
    commits, then the stock is issued, then the outcome is recorded.

    Returns the invoice whatever happens. Check `invoice.status`: a caller that assumes
    success will happily tell a user their invoice is done when the stock never moved.
    """
    gateway = gateway or get_gateway()
    invoice = draft_invoice(
        customer_id, lines=lines, location_id=location_id, invoice_date=invoice_date,
        reference=reference, customer_order_ref=customer_order_ref, notes=notes, by=by,
        gateway=gateway)
    return issue_stock_for(invoice, gateway=gateway, by=by)


@transaction.atomic
def draft_invoice(customer_id, *, lines, location_id, invoice_date=None, reference=None,
                  customer_order_ref=None, notes=None, by=None, gateway=None):
    """Phase one: price it, tax it, write it as PENDING_STOCK. Commits on return.

    Everything that needs the stock system — the price quote, the tax rate, the pack
    maths — is asked for HERE, before anything is written, so a failure leaves nothing
    behind. Nothing is recomputed later: the rates and the convention are stamped, and
    that is what makes the invoice immutable.
    """
    gateway = gateway or get_gateway()

    if not customer_id:
        raise DebtorError("An invoice needs a customer.")
    customer = Customer.objects.filter(id=customer_id).first()
    if customer is None:
        raise DebtorError("No such customer.")
    clean = [l for l in (lines or []) if Decimal(str(l.get("quantity") or 0)) > 0]
    if not clean:
        raise DebtorError("Add at least one line with a quantity.")
    if not location_id:
        raise DebtorError("Choose where the stock is issued from.")

    # Hold / inactive up front, so nothing is written for an account that can't trade.
    # The credit LIMIT needs the invoice value and is checked once the lines are priced.
    ok, why = credit_check(customer)
    if not ok:
        raise DebtorError(why)

    when = invoice_date or timezone.now()
    on_date = timezone.localtime(when).date() if timezone.is_aware(when) else when.date()

    location = next((l for l in gateway.locations() if l["id"] == int(location_id)), None)
    if location is None:
        raise DebtorError("That location is not available.")
    branch_id = location["branch"]["id"]
    include_tax = gateway.prices_include_tax()

    level_id = customer.price_level_id
    level_name = customer.price_level_name

    prepared, excl_total, tax_total = [], Z, Z
    for line in clean:
        product = gateway.product(line["product_id"])
        resolved = gateway.resolve_pack(
            product["id"], line.get("pack_id"), line["quantity"])

        entered = line.get("unit_price")
        if entered in (None, ""):
            # Priced from the customer's level — never computed locally. The level's
            # rule and any pinned quantity break only exist in the stock system.
            quoted = gateway.quote(product["id"], pack_id=line.get("pack_id"),
                                   level_id=level_id)
            entered = quoted["price"]
            level_name = level_name or quoted.get("level")
        entered = Decimal(str(entered))
        unit_price = entered / resolved["pack_size"] if resolved["pack_size"] else entered

        rate = gateway.tax_rate(product["id"], branch_id, on_date)["rate"]
        excl, tax = split_tax(resolved["base_qty"] * unit_price, rate, include_tax)
        excl_total += excl
        tax_total += tax

        prepared.append(dict(
            stock_product_id=product["id"], sku=product.get("sku"),
            description=product.get("name"), unit_label=product.get("unit_label"),
            quantity=resolved["base_qty"], unit_price=unit_price, tax_rate=rate,
            excl_amount=excl, tax_amount=tax,
            stock_pack_id=resolved["pack_id"], pack_size=resolved["pack_size"],
            pack_quantity=Decimal(str(line["quantity"])),
            pack_label=resolved["pack_label"]))

    gross_total = excl_total + tax_total

    # Now the invoice has a value, test it against the limit. `additional` is required:
    # this invoice is not on the ledger yet, so the balance does not include it.
    ok, why = credit_check(customer, additional=gross_total)
    if not ok:
        raise DebtorError(why)

    invoice = Invoice.objects.create(
        invoice_number=next_number(Invoice, "invoice_number", "INV"),
        customer=customer, origin=InvoiceOrigin.DIRECT,
        status=InvoiceStatus.PENDING_STOCK, issue_key=str(uuid.uuid4()),
        stock_location_id=location["id"], location_name=location.get("full_name"),
        stock_branch_id=branch_id, branch_name=location["branch"].get("name"),
        price_level_id=level_id, price_level_name=level_name,
        invoice_date=when,
        # Stamped from the customer's terms at capture, so re-negotiated terms never
        # re-date history.
        due_date=_due(on_date, customer),
        reference=reference, customer_order_ref=customer_order_ref,
        prices_include_tax=include_tax, notes=notes, created_by=by,
        excl_total=excl_total, tax_total=tax_total, gross_total=gross_total)

    for row in prepared:
        InvoiceLine.objects.create(invoice=invoice, **row)
    return invoice


def _due(on_date, customer):
    from datetime import timedelta
    return on_date + timedelta(days=customer.payment_terms_days or 0)


def issue_stock_for(invoice, *, gateway=None, by=None):
    """Phase two: move the stock, and record what happened.

    Safe to call again on a PENDING_STOCK or FAILED invoice — that IS the retry, and it
    reuses the same `issue_key`, so a call that actually landed the first time replays
    rather than issuing twice.
    """
    gateway = gateway or get_gateway()

    if invoice.status == InvoiceStatus.ISSUED:
        return invoice                                  # already done; not an error
    if invoice.is_cancelled:
        raise DebtorError("This invoice is cancelled.")

    lines = [{"product_id": l.stock_product_id,
              "quantity": l.pack_quantity if l.stock_pack_id else l.quantity,
              "unit_price": l.unit_price * (l.pack_size or 1),
              "pack_id": l.stock_pack_id}
             for l in invoice.lines.all()]

    try:
        result = gateway.issue_stock(
            invoice.issue_key, location_id=invoice.stock_location_id, lines=lines,
            effective_date=invoice.invoice_date, reference=invoice.invoice_number,
            customer_ref=invoice.customer.code or invoice.customer.name,
            price_level_id=invoice.price_level_id, notes=invoice.notes,
            issued_by=by or invoice.created_by)
    except StockError as exc:
        # Understood and refused. A person has to fix the cause — retrying unchanged
        # will fail the same way — so it is recorded where they will see it.
        Invoice.objects.filter(id=invoice.id).update(
            status=InvoiceStatus.FAILED, stock_error=str(exc)[:500])
        invoice.refresh_from_db()
        return invoice
    except StockUnavailable as exc:
        # We do NOT know whether the stock moved. Leave it PENDING_STOCK — `retry_issue`
        # replays the same key, which is a no-op if it did land.
        Invoice.objects.filter(id=invoice.id).update(stock_error=str(exc)[:500])
        invoice.refresh_from_db()
        return invoice

    with transaction.atomic():
        costs = {l["product_id"]: l for l in result.get("lines", [])}
        for line in invoice.lines.all():
            reported = costs.get(line.stock_product_id)
            if reported:
                line.unit_cost = reported["unit_cost"]
                line.save(update_fields=["unit_cost"])
        Invoice.objects.filter(id=invoice.id).update(
            status=InvoiceStatus.ISSUED,
            stock_sale_id=result.get("sale_id"),
            stock_reference=result.get("sale_number"),
            cost_total=result.get("cost_total") or Z,
            stock_issued_utc=timezone.now(),
            stock_error=None)
    invoice.refresh_from_db()
    return invoice


def retry_unissued(*, gateway=None, limit=50, by=None):
    """Finish every invoice whose stock never confirmed. Safe to run on a schedule.

    This is what stops a network blip becoming a lost invoice. It is idempotent by
    construction — each retry replays its own `issue_key`.
    """
    gateway = gateway or get_gateway()
    pending = (Invoice.objects
               .filter(status__in=(InvoiceStatus.PENDING_STOCK, InvoiceStatus.FAILED),
                       cancelled_utc__isnull=True)
               .order_by("invoice_date")[:limit])
    done, still_stuck = 0, 0
    for invoice in list(pending):
        result = issue_stock_for(invoice, gateway=gateway, by=by)
        if result.status == InvoiceStatus.ISSUED:
            done += 1
        else:
            still_stuck += 1
    return {"issued": done, "still_unissued": still_stuck}


@transaction.atomic
def cancel_invoice(invoice_id, *, by=None, reason=None):
    """Cancel an invoice. It leaves the ledger outright rather than being credited.

    Only an invoice whose stock never issued can be cancelled here — once the goods are
    out, the customer had them, and reversing that is a credit note (which puts the
    stock back and leaves both documents on the record).
    """
    invoice = Invoice.objects.get(id=invoice_id)
    if invoice.is_cancelled:
        raise DebtorError("This invoice is already cancelled.")
    if invoice.status == InvoiceStatus.ISSUED:
        raise DebtorError(
            f"{invoice.invoice_number} has already issued stock "
            f"({invoice.stock_reference}). Raise a credit note instead — that puts the "
            f"goods back and leaves both documents on the record.")
    invoice.cancelled_utc = timezone.now()
    invoice.cancelled_by = by
    invoice.cancellation_reason = reason
    invoice.save(update_fields=["cancelled_utc", "cancelled_by", "cancellation_reason"])
    return invoice


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------
@transaction.atomic
def create_receipt(customer_id, amount, *, receipt_date=None, method=None,
                   reference=None, notes=None, by=None):
    """Record money in. Credits the account; never touches stock.

    Notably this needs no gateway at all, so taking payments keeps working when Stock
    AI is unreachable — which is the right way round, since a customer paying is not
    contingent on anything the stock system knows.
    """
    amount = Decimal(str(amount or 0))
    if amount <= 0:
        raise DebtorError("A receipt needs an amount greater than zero.")
    if not Customer.objects.filter(id=customer_id).exists():
        raise DebtorError("Choose a customer.")
    return CustomerReceipt.objects.create(
        receipt_number=next_number(CustomerReceipt, "receipt_number", "REC"),
        customer_id=customer_id, amount=amount,
        receipt_date=receipt_date or timezone.now(),
        method=method if method is not None else ReceiptMethod.EFT,
        reference=reference, notes=notes, created_by=by)


# ---------------------------------------------------------------------------
# Credit notes
# ---------------------------------------------------------------------------
def create_credit_note(customer_id, *, kind, lines=None, amount=None, location_id=None,
                       invoice_id=None, credit_date=None, reason=None, notes=None,
                       by=None, gateway=None):
    """Credit an account, optionally taking the goods back into stock.

    FINANCIAL is a pure account credit — a price correction, settlement discount or
    write-off — and touches no stock, so it works with Stock AI unreachable.

    RETURN_TO_STOCK follows the same two-phase shape as an invoice: the note is written
    first, then the goods are returned through the gateway, then the outcome recorded.
    The account is credited the moment the note exists, deliberately: the customer is
    owed the money whether or not the warehouse has processed the goods yet.
    """
    gateway = gateway or get_gateway()
    kind = int(kind)

    if kind == CustomerCreditKind.FINANCIAL:
        return _financial_credit(customer_id, amount, invoice_id=invoice_id,
                                 credit_date=credit_date, reason=reason, notes=notes,
                                 by=by)

    note = _draft_return(customer_id, lines=lines, location_id=location_id,
                         invoice_id=invoice_id, credit_date=credit_date, reason=reason,
                         notes=notes, by=by, gateway=gateway)
    return return_stock_for(note, gateway=gateway)


@transaction.atomic
def _financial_credit(customer_id, amount, *, invoice_id=None, credit_date=None,
                      reason=None, notes=None, by=None):
    amount = Decimal(str(amount or 0))
    if amount <= 0:
        raise DebtorError("A financial credit note needs an amount greater than zero.")
    return CustomerCreditNote.objects.create(
        credit_number=next_number(CustomerCreditNote, "credit_number", "CCN"),
        customer_id=customer_id, kind=CustomerCreditKind.FINANCIAL, amount=amount,
        invoice_id=invoice_id, credit_date=credit_date or timezone.now(),
        reason=reason, notes=notes, created_by=by)


@transaction.atomic
def _draft_return(customer_id, *, lines, location_id, invoice_id=None, credit_date=None,
                  reason=None, notes=None, by=None, gateway=None):
    gateway = gateway or get_gateway()
    clean = [l for l in (lines or []) if Decimal(str(l.get("quantity") or 0)) > 0]
    if not clean:
        raise DebtorError("Add at least one line with a quantity to return.")
    if not location_id:
        raise DebtorError("Choose where the returned stock goes.")

    when = credit_date or timezone.now()
    on_date = timezone.localtime(when).date() if timezone.is_aware(when) else when.date()
    location = next((l for l in gateway.locations() if l["id"] == int(location_id)), None)
    if location is None:
        raise DebtorError("That location is not available.")
    branch_id = location["branch"]["id"]
    include_tax = gateway.prices_include_tax()

    note = CustomerCreditNote.objects.create(
        credit_number=next_number(CustomerCreditNote, "credit_number", "CCN"),
        customer_id=customer_id, kind=CustomerCreditKind.RETURN_TO_STOCK,
        stock_location_id=location["id"], location_name=location.get("full_name"),
        stock_branch_id=branch_id, invoice_id=invoice_id,
        issue_key=str(uuid.uuid4()), credit_date=when,
        reason=reason, notes=notes, created_by=by)

    gross, excl_total = Z, Z
    for line in clean:
        product = gateway.product(line["product_id"])
        resolved = gateway.resolve_pack(product["id"], line.get("pack_id"), line["quantity"])
        entered = Decimal(str(line.get("unit_price") or 0))
        unit_price = entered / resolved["pack_size"] if resolved["pack_size"] else entered
        rate = gateway.tax_rate(product["id"], branch_id, on_date)["rate"]
        excl, tax = split_tax(resolved["base_qty"] * unit_price, rate, include_tax)

        # Back on at what it left at where we know it (the invoice line's own cost),
        # else at today's cost — so the COGS reversal matches the sale.
        unit_cost = _return_cost(line.get("invoice_line_id"), product["id"],
                                 location["id"], gateway)

        CustomerCreditNoteLine.objects.create(
            credit_note=note, stock_product_id=product["id"], sku=product.get("sku"),
            description=product.get("name"), unit_label=product.get("unit_label"),
            invoice_line_id=line.get("invoice_line_id"),
            quantity=resolved["base_qty"], unit_price=unit_price, unit_cost=unit_cost,
            excl_amount=excl, tax_amount=tax, tax_rate=rate,
            stock_pack_id=resolved["pack_id"], pack_size=resolved["pack_size"],
            pack_quantity=Decimal(str(line["quantity"])),
            pack_label=resolved["pack_label"])
        gross += excl + tax
        excl_total += excl

    note.amount = gross
    note.excl_amount = excl_total
    note.save(update_fields=["amount", "excl_amount"])
    return note


def _return_cost(invoice_line_id, product_id, location_id, gateway):
    if invoice_line_id:
        row = (InvoiceLine.objects.filter(id=invoice_line_id,
                                          stock_product_id=product_id)
               .values_list("unit_cost", flat=True).first())
        if row:
            return Decimal(row)
    return gateway.current_cost(product_id, location_id)


def return_stock_for(note, *, gateway=None):
    """Phase two for a return. Retryable, same idempotency contract as an issue."""
    gateway = gateway or get_gateway()
    if note.stock_returned_utc is not None:
        return note

    lines = [{"product_id": l.stock_product_id,
              "quantity": l.pack_quantity if l.stock_pack_id else l.quantity,
              "unit_price": l.unit_price * (l.pack_size or 1),
              "pack_id": l.stock_pack_id}
             for l in note.lines.all()]
    try:
        gateway.return_stock(
            note.issue_key, location_id=note.stock_location_id, lines=lines,
            effective_date=note.credit_date, reference=note.credit_number)
    except (StockError, StockUnavailable) as exc:
        # The account is credited either way — the customer is owed the money whether
        # or not the warehouse has booked the goods back in. Only the stock side is
        # outstanding, and it is recorded so someone can chase it.
        CustomerCreditNote.objects.filter(id=note.id).update(stock_error=str(exc)[:500])
        note.refresh_from_db()
        return note

    CustomerCreditNote.objects.filter(id=note.id).update(
        stock_returned_utc=timezone.now(), stock_error=None)
    note.refresh_from_db()
    return note
