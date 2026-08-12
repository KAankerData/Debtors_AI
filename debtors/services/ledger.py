"""The debtors (accounts receivable) ledger — the read side.

Three documents move a customer's account, and nothing else does:

    invoice       DEBITS the account.   (see services/invoicing.py)
    receipt       CREDITS it.
    credit note   CREDITS it.

**Balance-forward, by design.** A receipt is not matched to particular invoices — there
is no allocation table and no one has to reconcile payments by hand. The age analysis
instead settles credits against the OLDEST debt at the moment it runs, which is what a
balance-forward statement means. The consequence to understand: ageing reflects the
balance *as at the report date*, so a back-dated receipt re-ages everything after it.
That is correct for balance-forward, and is exactly why we don't store the buckets.

**A debtor owes the GROSS.** Whatever convention prices were captured in, the account is
debited VAT-inclusive, because that is what the customer actually pays. Revenue takes
the excl half of the same split.

**Only ISSUED invoices count.** This is the one thing that differs from the in-repo
version. An invoice is written here before its stock is issued in Stock AI (two
databases, no shared transaction — see `services/invoicing`), so between the two it
exists but the customer does not owe it. Every query below filters on it, and
`unissued()` is what surfaces the ones that got stuck.

This module reads **only debtors' own tables** — no gateway, no HTTP. A balance is three
cheap queries, and the customer book keeps working when Stock AI is unreachable.
"""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from debtors.enums import DebtorEntryType, InvoiceStatus
from debtors.models import Customer, CustomerCreditNote, CustomerReceipt, Invoice

Z = Decimal("0")

# Ageing buckets, in days. A balance is "Current" until it is 30 days old, then rolls
# 30 / 60 / 90, and everything 120+ lands in the last bucket.
BUCKET_DAYS = (30, 60, 90, 120)
BUCKET_LABELS = ("Current", "30 days", "60 days", "90 days", "120+ days")


def on_the_ledger():
    """The invoices a customer actually owes: issued, and not cancelled."""
    return Invoice.objects.filter(
        status=InvoiceStatus.ISSUED, cancelled_utc__isnull=True)


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------
def entries(customer_ids=None, *, date_to=None, date_from=None):
    """Raw ledger rows for the given customers, oldest first.

    Each row is ``{customer_id, type, date, number, description, debit, credit}``.
    `date_from` is for statements (a window); ageing and balances leave it open so they
    see the whole history up to `date_to`.
    """
    date_to = date_to or timezone.localdate()
    rows = []

    invoices = on_the_ledger().filter(invoice_date__date__lte=date_to)
    receipts = CustomerReceipt.objects.filter(receipt_date__date__lte=date_to)
    credits = CustomerCreditNote.objects.filter(credit_date__date__lte=date_to)
    if customer_ids is not None:
        ids = list(customer_ids)
        invoices = invoices.filter(customer_id__in=ids)
        receipts = receipts.filter(customer_id__in=ids)
        credits = credits.filter(customer_id__in=ids)
    if date_from:
        invoices = invoices.filter(invoice_date__date__gte=date_from)
        receipts = receipts.filter(receipt_date__date__gte=date_from)
        credits = credits.filter(credit_date__date__gte=date_from)

    for iid, cust_id, number, when, due, ref, gross in invoices.values_list(
            "id", "customer_id", "invoice_number", "invoice_date", "due_date",
            "reference", "gross_total"):
        rows.append({
            "customer_id": cust_id, "type": DebtorEntryType.INVOICE,
            "date": timezone.localtime(when).date(), "due_date": due,
            "number": number, "doc_id": iid,
            "description": f"Invoice {number}" + (f" · {ref}" if ref else ""),
            "debit": Decimal(gross or 0), "credit": Z,
        })

    for rid, cust_id, number, when, amount, method, ref in receipts.values_list(
            "id", "customer_id", "receipt_number", "receipt_date", "amount",
            "method", "reference"):
        label = dict(CustomerReceipt._meta.get_field("method").choices).get(method, "")
        rows.append({
            "customer_id": cust_id, "type": DebtorEntryType.RECEIPT,
            "date": timezone.localtime(when).date(), "due_date": None,
            "number": number, "doc_id": rid,
            "description": f"Receipt {number}" + (f" · {label}" if label else "")
                           + (f" {ref}" if ref else ""),
            "debit": Z, "credit": Decimal(amount or 0),
        })

    for cid, cust_id, number, when, amount, reason in credits.values_list(
            "id", "customer_id", "credit_number", "credit_date", "amount", "reason"):
        rows.append({
            "customer_id": cust_id, "type": DebtorEntryType.CREDIT_NOTE,
            "date": timezone.localtime(when).date(), "due_date": None,
            "number": number, "doc_id": cid,
            "description": f"Credit note {number}" + (f" · {reason}" if reason else ""),
            "debit": Z, "credit": Decimal(amount or 0),
        })

    # Oldest first, invoices before the credits that settle them on the same day.
    rows.sort(key=lambda r: (r["date"], r["type"] != DebtorEntryType.INVOICE, r["number"]))
    return rows


def balances(customer_ids=None, *, as_at=None):
    """{customer_id: balance owing} as at a date. Positive = the customer owes us."""
    out = defaultdict(lambda: Z)
    for row in entries(customer_ids, date_to=as_at):
        out[row["customer_id"]] += row["debit"] - row["credit"]
    return out


def balance(customer_id, *, as_at=None):
    """What one customer owes as at a date."""
    return balances([customer_id], as_at=as_at)[customer_id]


# ---------------------------------------------------------------------------
# Age analysis
# ---------------------------------------------------------------------------
def _age_one(rows, as_at):
    """Bucket one customer's rows, settling credits oldest-debt-first.

    A customer in credit (paid more than invoiced) reports the excess as a negative
    Current figure rather than being spread backwards, so the row still sums to the
    true balance.
    """
    debts = [[r["date"], r["debit"]] for r in rows if r["debit"] > 0]
    debts.sort(key=lambda d: d[0])
    credit_pool = sum((r["credit"] for r in rows), Z)

    for debt in debts:                      # oldest debt absorbs the payments first
        if credit_pool <= 0:
            break
        take = min(debt[1], credit_pool)
        debt[1] -= take
        credit_pool -= take

    buckets = [Z] * len(BUCKET_LABELS)
    for when, residue in debts:
        if residue <= 0:
            continue
        age = (as_at - when).days
        index = len(BUCKET_DAYS)            # 120+ unless an earlier bound matches
        for i, bound in enumerate(BUCKET_DAYS):
            if age < bound:
                index = i
                break
        buckets[index] += residue

    if credit_pool > 0:                     # unapplied credit — the account is in credit
        buckets[0] -= credit_pool
    return buckets, sum(buckets, Z)


def age_analysis(*, as_at=None, customer_ids=None, include_settled=False):
    """Ageing for every (or the given) customer, ordered by name."""
    as_at = as_at or timezone.localdate()
    rows = entries(customer_ids, date_to=as_at)

    by_customer = defaultdict(list)
    for row in rows:
        by_customer[row["customer_id"]].append(row)

    customers = Customer.objects.all()
    if customer_ids is not None:
        customers = customers.filter(id__in=list(customer_ids))

    out = []
    for cust in customers:
        buckets, total = _age_one(by_customer.get(cust.id, []), as_at)
        if not include_settled and total == 0:
            continue
        oldest = min((r["date"] for r in by_customer.get(cust.id, []) if r["debit"] > 0),
                     default=None)
        out.append({
            "customer_id": cust.id, "customer": cust.name, "code": cust.code or "",
            "price_level": cust.price_level_name or "",
            "terms": cust.payment_terms_days, "credit_limit": cust.credit_limit,
            "on_hold": cust.on_hold, "buckets": buckets, "total": total,
            "oldest_invoice": oldest,
            "over_limit": bool(cust.credit_limit and total > cust.credit_limit),
        })
    out.sort(key=lambda r: r["customer"].lower())
    return out


def age_totals(rows):
    """Column totals for an age-analysis result (the report footer)."""
    totals = [Z] * len(BUCKET_LABELS)
    for row in rows:
        for i, value in enumerate(row["buckets"]):
            totals[i] += value
    return {"buckets": totals, "total": sum(totals, Z)}


# ---------------------------------------------------------------------------
# Statement
# ---------------------------------------------------------------------------
def statement(customer, *, date_from, date_to=None):
    """Opening balance, the period's entries with a running balance, closing, ageing."""
    date_to = date_to or timezone.localdate()

    opening = Z
    if date_from:
        opening = balances([customer.id],
                           as_at=date_from - timedelta(days=1))[customer.id]

    rows = entries([customer.id], date_from=date_from, date_to=date_to)
    running = opening
    for row in rows:
        running += row["debit"] - row["credit"]
        row["balance"] = running

    # Age at the statement date but never past today. The ledger window legitimately
    # runs to `date_to` (a report range often ends at year-end), but ageing to a FUTURE
    # date would call every invoice months old and dump the whole balance into 120+ —
    # and disagree with the age-analysis report for the same customer.
    age_at = min(date_to, timezone.localdate())
    buckets, total = _age_one(entries([customer.id], date_to=age_at), age_at)
    return {
        "customer": customer, "date_from": date_from, "date_to": date_to,
        "opening": opening, "entries": rows, "closing": running,
        "buckets": list(zip(BUCKET_LABELS, buckets)), "aged_total": total,
    }


# ---------------------------------------------------------------------------
# Profitability
# ---------------------------------------------------------------------------
def profitability(customer_id, *, date_from=None, date_to=None):
    """What we've actually MADE from a customer: revenue less cost of sales.

    Revenue is the invoices' stamped EXCL-VAT total, because cost is excl VAT and
    comparing the two otherwise flatters every account by the whole VAT rate.

    Cost is `Invoice.cost_total`, copied from what Stock AI reported when it issued the
    goods. It cannot be joined to `Consumption` across a database boundary — and the
    copy is better anyway: it is the cost AT THE TIME, which is what gross profit wants.
    """
    invoices = on_the_ledger().filter(customer_id=customer_id)
    if date_from:
        invoices = invoices.filter(invoice_date__date__gte=date_from)
    if date_to:
        invoices = invoices.filter(invoice_date__date__lte=date_to)

    revenue = cost = Z
    count = 0
    for excl, line_cost in invoices.values_list("excl_total", "cost_total"):
        revenue += Decimal(excl or 0)
        cost += Decimal(line_cost or 0)
        count += 1

    notes = CustomerCreditNote.objects.filter(customer_id=customer_id)
    if date_from:
        notes = notes.filter(credit_date__date__gte=date_from)
    if date_to:
        notes = notes.filter(credit_date__date__lte=date_to)

    credits = Z
    for note in notes.prefetch_related("lines"):
        credits += Decimal(note.excl_amount or 0)
        revenue -= Decimal(note.excl_amount or 0)
        if note.returns_stock:
            for line in note.lines.all():
                cost -= line.cost

    profit = revenue - cost
    return {
        "revenue": revenue, "cost": cost, "profit": profit,
        "gp_pct": (profit / revenue * Decimal("100")) if revenue else Z,
        "invoices": count, "credits": credits,
    }


# ---------------------------------------------------------------------------
# The stuck ones
# ---------------------------------------------------------------------------
def unissued():
    """Invoices written here whose stock never confirmed in Stock AI.

    Nothing else surfaces these: they are deliberately absent from every balance,
    statement and age analysis, because the customer does not owe them yet. Without a
    screen driven by this query they would simply be invisible, which is how a network
    blip turns into a month-end that doesn't add up.
    """
    return (Invoice.objects
            .filter(status__in=(InvoiceStatus.PENDING_STOCK, InvoiceStatus.FAILED),
                    cancelled_utc__isnull=True)
            .select_related("customer").order_by("invoice_date"))
