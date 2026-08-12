"""Debtors screens.

Thin views — every figure comes from `services/ledger.py` (the read side) and
`services/invoicing.py` (the write side). Ported from the in-repo app, with two changes
that follow from running as a separate service:

* anything that needs the catalog, a price or a location asks the **gateway**, never a
  model import;
* invoices have an issue state, so the list, the detail page and a dedicated
  "awaiting stock" screen all have to show it. An invoice that never issued is absent
  from every balance — if the UI didn't surface it, nothing would.
"""

from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST

from core.lists import apply_sort, in_range, paginate, parse_lines, report_range_dates
from stocklink.base import StockError, StockUnavailable, get_gateway

from .enums import CustomerCreditKind, InvoiceStatus, ReceiptMethod
from .models import Customer, CustomerCreditNote, CustomerReceipt, Invoice
from .services import invoicing, ledger
from .services.invoicing import DebtorError

Z = Decimal("0")


def _dec(value, default=Z):
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, AttributeError, ValueError):
        return default


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _when(value):
    """A posted yyyy-mm-dd as an aware datetime, else now (so time-of-day is kept)."""
    from datetime import date as _date
    if not value:
        return timezone.now()
    try:
        parsed = _date.fromisoformat(value)
    except ValueError:
        return timezone.now()
    now = timezone.localtime()
    if parsed == now.date():
        return timezone.now()
    return timezone.make_aware(
        timezone.datetime.combine(parsed, timezone.datetime.min.time().replace(hour=12)))


# ---------------------------------------------------------------------------
# Customers
# ---------------------------------------------------------------------------
@login_required
def customer_list(request):
    """Accounts with their live balance — the debtors book front page."""
    term = request.GET.get("q", "").strip()
    qs = Customer.objects.all()
    if term:
        from django.db.models import Q
        qs = qs.filter(Q(name__icontains=term) | Q(code__icontains=term)
                       | Q(contact_name__icontains=term) | Q(email__icontains=term))
    qs = apply_sort(request, qs, {
        "name": "name", "code": "code", "contact": "contact_name",
        "email": "email", "terms": "payment_terms_days", "limit": "credit_limit",
    }, default="name")

    page, per, base_qs = paginate(request, qs)
    ids = [c.id for c in page.object_list]
    owing = ledger.balances(ids)          # one pass, not a query per row
    for c in page.object_list:
        c.balance = owing.get(c.id, Z)
        c.over_limit = bool(c.credit_limit and c.balance > c.credit_limit)

    return render(request, "debtors/customer_list.html", {
        "customers": page.object_list, "page_obj": page, "per_page": per,
        "base_qs": base_qs, "q": term,
        "total_owing": sum(owing.values(), Z),
    })


@login_required
def customer_detail(request, pk):
    """The account: balance, ageing, and the ledger over the top-bar range."""
    from .enums import DebtorEntryType

    customer = get_object_or_404(Customer, pk=pk)
    d_from, d_to = report_range_dates(request)
    show_all = request.GET.get("ledger") == "all"
    statement = ledger.statement(
        customer, date_from=None if show_all else d_from, date_to=d_to)

    doc_route = {
        int(DebtorEntryType.INVOICE): "invoice_print",
        int(DebtorEntryType.RECEIPT): "receipt_print",
        int(DebtorEntryType.CREDIT_NOTE): "customer_credit_print",
    }
    for row in statement["entries"]:
        route = doc_route.get(int(row["type"]))
        row["doc_url"] = (reverse(route, args=[row["doc_id"]]) + "?embed=1") if route else ""

    trading = ledger.profitability(
        customer.id, date_from=None if show_all else d_from, date_to=d_to)

    limit = Decimal(customer.credit_limit or 0)
    balance = statement["closing"]
    credit = {
        "limited": limit > 0, "limit": limit, "used": balance,
        "available": (limit - balance) if limit > 0 else None,
        "pct": int(min(max(balance / limit * 100, 0), 100)) if limit > 0 else 0,
    }
    credit["tone"] = ("error" if credit["pct"] >= 100 else
                      "warning" if credit["pct"] >= 75 else "success")

    return render(request, "debtors/customer_detail.html", {
        "customer": customer, "st": statement, "trading": trading, "credit": credit,
        "d_from": d_from, "d_to": d_to, "today": timezone.localdate(),
        "show_all": show_all, "balance": balance,
        "entry_count": len(statement["entries"]),
        # Invoices for this account that never issued — they are not in the ledger
        # above, so the page would otherwise imply the account is fully settled.
        "unissued": ledger.unissued().filter(customer_id=customer.id),
        "statement_url": reverse("statement_print", args=[customer.id]) + "?embed=1",
    })


@login_required
def customer_form(request, pk=None):
    if not request.user.can_manage_debtors:
        messages.error(request, "You don't have permission to manage customer accounts.")
        return redirect("customer_list")

    customer = get_object_or_404(Customer, pk=pk) if pk else None
    gateway = get_gateway()
    try:
        levels = gateway.price_levels()
    except (StockError, StockUnavailable):
        # Editing an account must not be blocked by the stock system being down; the
        # level picker just can't be offered. The stored level is left untouched.
        levels = []

    if request.method == "POST":
        c = customer or Customer()
        for field in ("name", "code", "contact_name", "email", "phone", "mobile", "fax",
                      "address", "postal_address", "delivery_address", "vat_number",
                      "gl_account", "notes"):
            setattr(c, field, request.POST.get(field, "").strip() or None)
        c.payment_terms_days = _int(request.POST.get("payment_terms_days"), 30)
        c.credit_limit = _dec(request.POST.get("credit_limit"))
        c.on_hold = request.POST.get("on_hold") == "on"
        c.is_active = request.POST.get("is_active") == "on"
        level_id = _int(request.POST.get("price_level")) or None
        if levels:
            c.price_level_id = level_id
            c.price_level_name = next(
                (l["name"] for l in levels if l["id"] == level_id), None)

        dupe = Customer.objects.filter(code__iexact=c.code) if c.code else None
        if dupe is not None and c.pk:
            dupe = dupe.exclude(pk=c.pk)
        if not c.name:
            messages.error(request, "Customer name is required.")
        elif dupe is not None and dupe.exists():
            messages.error(request, f"Account code '{c.code}' is already used.")
            customer = c
        else:
            c.save()
            messages.success(request, f"Customer '{c.name}' saved.")
            return redirect("customer_detail", pk=c.id)

    return render(request, "debtors/customer_form.html", {
        "customer": customer, "levels": levels,
    })


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------
@login_required
def invoice_list(request):
    term = request.GET.get("q", "").strip()
    qs = Invoice.objects.select_related("customer")
    if term:
        from django.db.models import Q
        qs = qs.filter(Q(invoice_number__icontains=term)
                       | Q(customer__name__icontains=term)
                       | Q(reference__icontains=term)
                       | Q(stock_reference__icontains=term))
    qs = in_range(request, qs, "invoice_date")
    qs = apply_sort(request, qs, {
        "number": "invoice_number", "customer": "customer__name",
        "date": "invoice_date", "due": "due_date", "total": "gross_total",
        "status": "status",
    }, default="-invoice_date")
    page, per, base_qs = paginate(request, qs)
    d_from, d_to = report_range_dates(request)
    today = timezone.localdate()
    for inv in page.object_list:
        inv.is_overdue = bool(inv.due_date and inv.due_date < today
                              and inv.on_the_ledger)
    return render(request, "debtors/invoice_list.html", {
        "invoices": page.object_list, "page_obj": page, "per_page": per,
        "base_qs": base_qs, "q": term, "d_from": d_from, "d_to": d_to,
        # Only ISSUED invoices are money owed, so only they are totalled — summing the
        # pending ones would disagree with every balance on the customer list.
        "range_total": sum((i.gross_total for i in page.object_list
                            if i.on_the_ledger), Z),
    })


@login_required
def invoice_detail(request, pk):
    invoice = get_object_or_404(
        Invoice.objects.select_related("customer").prefetch_related("lines"), pk=pk)

    siblings = list(Invoice.objects.filter(customer_id=invoice.customer_id)
                    .order_by("-invoice_date", "-id")
                    .values_list("id", "invoice_number"))
    index = next((i for i, (sid, _n) in enumerate(siblings) if sid == invoice.id), None)
    prev_row = siblings[index + 1] if index is not None and index + 1 < len(siblings) else None
    next_row = siblings[index - 1] if index else None

    return render(request, "debtors/invoice_detail.html", {
        "inv": invoice, "lines": invoice.lines.all(),
        "balance": ledger.balance(invoice.customer_id),
        "is_overdue": bool(invoice.due_date and invoice.on_the_ledger
                           and invoice.due_date < timezone.localdate()),
        "prev_id": prev_row[0] if prev_row else None,
        "prev_name": prev_row[1] if prev_row else "",
        "next_id": next_row[0] if next_row else None,
        "next_name": next_row[1] if next_row else "",
        "doc_url": reverse("invoice_print", args=[invoice.id]) + "?embed=1",
    })


@login_required
def invoice_create(request):
    if not request.user.can_manage_debtors:
        messages.error(request, "You don't have permission to raise invoices.")
        return redirect("invoice_list")

    gateway = get_gateway()
    try:
        products = gateway.products(sellable=True, page_size=500)
        locations = gateway.locations()
    except (StockError, StockUnavailable) as exc:
        # No catalog means no invoice — and saying so plainly beats an empty dropdown
        # that looks like "there are no products".
        messages.error(request, f"Can't reach the stock system, so there is no catalog "
                                f"to invoice from. {exc}")
        return redirect("stock_link_status")

    if request.method == "POST":
        rows = parse_lines(request, ["product", "quantity", "unit_price", "pack"])
        lines = [{
            "product_id": _int(r["product"]),
            "quantity": r["quantity"],
            # Blank means "price it from the level" — never coerce to 0, which would
            # invoice the line free.
            "unit_price": r["unit_price"] if str(r["unit_price"]).strip() else None,
            "pack_id": _int(r["pack"]) or None,
        } for r in rows if r["product"] and _dec(r["quantity"]) > 0]

        try:
            invoice = invoicing.create_invoice(
                _int(request.POST.get("customer")), lines=lines,
                location_id=_int(request.POST.get("location")) or None,
                invoice_date=_when(request.POST.get("invoice_date")),
                reference=request.POST.get("reference", "").strip() or None,
                customer_order_ref=request.POST.get("customer_order_ref", "").strip() or None,
                notes=request.POST.get("notes", "").strip() or None,
                by=request.user.get_username(), gateway=gateway)
        except DebtorError as exc:
            messages.error(request, str(exc))
        else:
            _report_issue(request, invoice)
            return redirect("invoice_detail", pk=invoice.id)

    customers = list(Customer.objects.filter(is_active=True))
    owing = ledger.balances([c.id for c in customers])
    for c in customers:
        c.balance = owing.get(c.id, Z)

    import json
    packs = {str(p["id"]): [{"id": k["id"], "name": k["name"],
                             "base": str(k["base_units"]), "label": k["label"]}
                            for k in p["packs"] if k.get("can_sell", True)]
             for p in products}
    return render(request, "debtors/invoice_form.html", {
        "customers": customers, "locations": locations, "products": products,
        "packs_json": json.dumps(packs),
        "today": timezone.localdate(),
        "preselect": _int(request.GET.get("customer")) or None,
    })


def _report_issue(request, invoice):
    """Tell the truth about what happened to the stock.

    Three outcomes, and a user must not be told "done" for two of them — the invoice is
    real either way, but the goods have not moved and the customer does not owe it yet.
    """
    if invoice.status == InvoiceStatus.ISSUED:
        messages.success(
            request,
            f"{invoice.invoice_number} raised for {invoice.customer.name} — "
            f"stock issued on {invoice.stock_reference}"
            + (f", due {invoice.due_date:%d %b %Y}." if invoice.due_date else "."))
    elif invoice.status == InvoiceStatus.FAILED:
        messages.warning(
            request,
            f"{invoice.invoice_number} was saved, but the stock system refused to issue "
            f"the goods: {invoice.stock_error} It is not on the customer's account until "
            f"that is fixed and it is retried.")
    else:
        messages.warning(
            request,
            f"{invoice.invoice_number} was saved, but the stock system did not confirm. "
            f"It is not on the customer's account yet — retry it from Awaiting stock.")


@login_required
def invoice_unissued(request):
    """Invoices whose stock never confirmed.

    Every other screen hides these on purpose — they are not on any balance, statement
    or age analysis, because the customer does not owe goods that never left. That makes
    this the ONLY place they appear, which is why the banner points here.
    """
    rows = ledger.unissued()
    return render(request, "debtors/invoice_unissued.html", {
        "invoices": rows,
        "pending": rows.filter(status=InvoiceStatus.PENDING_STOCK).count(),
        "failed": rows.filter(status=InvoiceStatus.FAILED).count(),
        "value": sum((i.gross_total for i in rows), Z),
    })


@login_required
@require_POST
def invoice_retry(request, pk=None):
    """Finish an invoice whose stock never issued. Safe to hammer.

    Each retry replays the invoice's own `issue_key`, so one that actually landed the
    first time returns the original sale rather than issuing a second time.
    """
    if not request.user.can_manage_debtors:
        messages.error(request, "You don't have permission to issue stock.")
        return redirect("invoice_unissued")

    gateway = get_gateway()
    if pk:
        invoice = get_object_or_404(Invoice, pk=pk)
        try:
            invoice = invoicing.issue_stock_for(
                invoice, gateway=gateway, by=request.user.get_username())
        except DebtorError as exc:
            messages.error(request, str(exc))
        else:
            _report_issue(request, invoice)
        return redirect("invoice_detail", pk=invoice.id)

    result = invoicing.retry_unissued(gateway=gateway, by=request.user.get_username())
    if result["issued"]:
        messages.success(request, f"Issued {result['issued']} invoice(s).")
    if result["still_unissued"]:
        messages.warning(
            request, f"{result['still_unissued']} still could not be issued — "
                     f"open one to see why.")
    if not result["issued"] and not result["still_unissued"]:
        messages.info(request, "Nothing was waiting.")
    return redirect("invoice_unissued")


@login_required
@require_POST
def invoice_cancel(request, pk):
    try:
        invoicing.cancel_invoice(pk, by=request.user.get_username(),
                                 reason=request.POST.get("reason", "").strip() or None)
    except DebtorError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Invoice cancelled.")
    return redirect("invoice_detail", pk=pk)


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------
@login_required
def receipt_list(request):
    term = request.GET.get("q", "").strip()
    qs = CustomerReceipt.objects.select_related("customer")
    if term:
        from django.db.models import Q
        qs = qs.filter(Q(receipt_number__icontains=term)
                       | Q(customer__name__icontains=term)
                       | Q(reference__icontains=term))
    qs = in_range(request, qs, "receipt_date")
    qs = apply_sort(request, qs, {
        "number": "receipt_number", "customer": "customer__name",
        "date": "receipt_date", "amount": "amount",
    }, default="-receipt_date")
    page, per, base_qs = paginate(request, qs)
    d_from, d_to = report_range_dates(request)
    return render(request, "debtors/receipt_list.html", {
        "receipts": page.object_list, "page_obj": page, "per_page": per,
        "base_qs": base_qs, "q": term, "d_from": d_from, "d_to": d_to,
        "range_total": sum((r.amount for r in page.object_list), Z),
    })


@login_required
def receipt_create(request):
    if not request.user.can_manage_debtors:
        messages.error(request, "You don't have permission to receipt payments.")
        return redirect("receipt_list")

    if request.method == "POST":
        try:
            receipt = invoicing.create_receipt(
                _int(request.POST.get("customer")), _dec(request.POST.get("amount")),
                receipt_date=_when(request.POST.get("receipt_date")),
                method=_int(request.POST.get("method"), ReceiptMethod.EFT),
                reference=request.POST.get("reference", "").strip() or None,
                notes=request.POST.get("notes", "").strip() or None,
                by=request.user.get_username())
        except DebtorError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f"Receipt {receipt.receipt_number} recorded.")
            return redirect("customer_detail", pk=receipt.customer_id)

    return render(request, "debtors/receipt_form.html", {
        "customers": Customer.objects.filter(is_active=True),
        "methods": ReceiptMethod.choices, "today": timezone.localdate(),
        "preselect": _int(request.GET.get("customer")) or None,
    })


# ---------------------------------------------------------------------------
# Credit notes
# ---------------------------------------------------------------------------
@login_required
def customer_credit_list(request):
    term = request.GET.get("q", "").strip()
    qs = CustomerCreditNote.objects.select_related("customer")
    if term:
        from django.db.models import Q
        qs = qs.filter(Q(credit_number__icontains=term)
                       | Q(customer__name__icontains=term) | Q(reason__icontains=term))
    qs = in_range(request, qs, "credit_date")
    qs = apply_sort(request, qs, {
        "number": "credit_number", "customer": "customer__name",
        "date": "credit_date", "amount": "amount",
    }, default="-credit_date")
    page, per, base_qs = paginate(request, qs)
    d_from, d_to = report_range_dates(request)
    return render(request, "debtors/customer_credit_list.html", {
        "notes": page.object_list, "page_obj": page, "per_page": per,
        "base_qs": base_qs, "q": term, "d_from": d_from, "d_to": d_to,
        "range_total": sum((n.amount for n in page.object_list), Z),
    })


@login_required
def customer_credit_create(request):
    if not request.user.can_manage_debtors:
        messages.error(request, "You don't have permission to raise credit notes.")
        return redirect("customer_credit_list")

    gateway = get_gateway()
    products, locations = [], []
    try:
        products = gateway.products(sellable=True, page_size=500)
        locations = gateway.locations()
    except (StockError, StockUnavailable):
        # A FINANCIAL credit note needs neither, and must stay possible when the stock
        # system is down — writing off a bad debt is not contingent on the warehouse.
        messages.warning(request, "The stock system is unreachable, so only a "
                                  "financial credit note can be raised right now.")

    if request.method == "POST":
        kind = _int(request.POST.get("kind"), CustomerCreditKind.RETURN_TO_STOCK)
        lines = []
        if kind == CustomerCreditKind.RETURN_TO_STOCK:
            rows = parse_lines(request, ["product", "quantity", "unit_price", "pack"])
            lines = [{
                "product_id": _int(r["product"]), "quantity": r["quantity"],
                "unit_price": r["unit_price"] or 0,
                "pack_id": _int(r["pack"]) or None,
            } for r in rows if r["product"] and _dec(r["quantity"]) > 0]
        try:
            note = invoicing.create_credit_note(
                _int(request.POST.get("customer")), kind=kind, lines=lines,
                amount=_dec(request.POST.get("amount")),
                location_id=_int(request.POST.get("location")) or None,
                credit_date=_when(request.POST.get("credit_date")),
                reason=request.POST.get("reason", "").strip() or None,
                notes=request.POST.get("notes", "").strip() or None,
                by=request.user.get_username(), gateway=gateway)
        except DebtorError as exc:
            messages.error(request, str(exc))
        else:
            if note.returns_stock and note.stock_returned_utc is None:
                messages.warning(
                    request,
                    f"{note.credit_number} raised and the account credited, but the "
                    f"stock system did not confirm the return: {note.stock_error}")
            else:
                messages.success(request, f"Credit note {note.credit_number} raised.")
            return redirect("customer_detail", pk=note.customer_id)

    import json
    packs = {str(p["id"]): [{"id": k["id"], "name": k["name"],
                             "base": str(k["base_units"]), "label": k["label"]}
                            for k in p["packs"] if k.get("can_sell", True)]
             for p in products}
    return render(request, "debtors/customer_credit_form.html", {
        "customers": Customer.objects.filter(is_active=True),
        "locations": locations, "products": products,
        "packs_json": json.dumps(packs),
        "kinds": CustomerCreditKind.choices, "today": timezone.localdate(),
        "preselect": _int(request.GET.get("customer")) or None,
        "stock_available": bool(products),
    })


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------
@login_required
def age_analysis_report(request):
    """Who owes what, and how old it is.

    Aged at the top-bar To date but never later than today: ageing into the future is
    meaningless — with a To date of 31 Dec every invoice would read months old and the
    whole book would land in 120+.
    """
    d_from, d_to = report_range_dates(request)
    as_at = min(d_to, timezone.localdate())
    rows = ledger.age_analysis(as_at=as_at)
    totals = ledger.age_totals(rows)
    overdue = sum(totals["buckets"][1:], Z)
    return render(request, "debtors/report_age_analysis.html", {
        "rows": rows, "totals": totals, "as_at": as_at, "overdue": overdue,
        "labels": ledger.BUCKET_LABELS,
    })


@login_required
def debtor_balances_report(request):
    """Every account's movement over the range: opening, invoiced, paid, closing."""
    d_from, d_to = report_range_dates(request)
    opening = _opening(d_from)
    closing = ledger.balances(as_at=d_to)
    period = ledger.entries(date_from=d_from, date_to=d_to)

    invoiced, received, credited = {}, {}, {}
    for row in period:
        cid = row["customer_id"]
        if row["debit"]:
            invoiced[cid] = invoiced.get(cid, Z) + row["debit"]
        elif int(row["type"]) == 2:
            received[cid] = received.get(cid, Z) + row["credit"]
        else:
            credited[cid] = credited.get(cid, Z) + row["credit"]

    touched = set(opening) | set(closing) | set(invoiced) | set(received) | set(credited)
    customers = {c.id: c for c in Customer.objects.filter(id__in=touched)}
    rows = []
    for cid, cust in customers.items():
        rows.append({
            "customer": cust.name, "customer_id": cid, "code": cust.code or "—",
            "level": cust.price_level_name or "—",
            "opening": opening.get(cid, Z), "invoiced": invoiced.get(cid, Z),
            "received": received.get(cid, Z), "credited": credited.get(cid, Z),
            "closing": closing.get(cid, Z),
        })
    rows.sort(key=lambda r: r["customer"].lower())
    return render(request, "debtors/report_debtor_balances.html", {
        "rows": rows, "d_from": d_from, "d_to": d_to,
        "totals": {k: sum((r[k] for r in rows), Z)
                   for k in ("opening", "invoiced", "received", "credited", "closing")},
    })


def _opening(d_from):
    from datetime import timedelta
    return ledger.balances(as_at=d_from - timedelta(days=1))


@login_required
def customer_ledger_report(request):
    """Every debtor document in the range."""
    d_from, d_to = report_range_dates(request)
    raw = ledger.entries(date_from=d_from, date_to=d_to)
    customers = {c.id: c for c in Customer.objects.all()}
    for row in raw:
        row["customer"] = customers[row["customer_id"]].name \
            if row["customer_id"] in customers else "—"
    return render(request, "debtors/report_customer_ledger.html", {
        "rows": raw, "d_from": d_from, "d_to": d_to,
        "debit_total": sum((r["debit"] for r in raw), Z),
        "credit_total": sum((r["credit"] for r in raw), Z),
    })


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------
def _letterhead(branch_id):
    """The branch's identity for a printed document — it lives in Stock AI.

    Falls back to a bare name rather than failing the print: a statement is still worth
    having without a logo, and a customer chasing a payment does not care why.
    """
    if not branch_id:
        return None
    try:
        return get_gateway().letterhead(branch_id)
    except (StockError, StockUnavailable):
        return None


@login_required
@xframe_options_sameorigin
def invoice_print(request, pk):
    """The TAX INVOICE. Everything on it was stamped when the invoice was raised."""
    invoice = get_object_or_404(
        Invoice.objects.select_related("customer").prefetch_related("lines"), pk=pk)
    vat_rows = {}
    for line in invoice.lines.all():
        bucket = vat_rows.setdefault(line.tax_rate,
                                     {"rate": line.tax_rate, "excl": Z, "tax": Z})
        bucket["excl"] += line.excl_amount
        bucket["tax"] += line.tax_amount
    return render(request, "debtors/print/invoice_print.html", {
        "inv": invoice, "lines": invoice.lines.all(),
        "vat_rows": sorted(vat_rows.values(), key=lambda v: v["rate"]),
        "branch": _letterhead(invoice.stock_branch_id),
        "embed": request.GET.get("embed") == "1",
        "back_url": reverse("invoice_detail", args=[pk]),
    })


@login_required
@xframe_options_sameorigin
def receipt_print(request, pk):
    receipt = get_object_or_404(
        CustomerReceipt.objects.select_related("customer"), pk=pk)
    return render(request, "debtors/print/receipt_print.html", {
        "r": receipt, "branch": None,
        "balance_after": ledger.balance(
            receipt.customer_id,
            as_at=timezone.localtime(receipt.receipt_date).date()),
        "embed": request.GET.get("embed") == "1",
    })


@login_required
@xframe_options_sameorigin
def customer_credit_print(request, pk):
    note = get_object_or_404(
        CustomerCreditNote.objects.select_related("customer").prefetch_related("lines"),
        pk=pk)
    return render(request, "debtors/print/customer_credit_print.html", {
        "cn": note, "branch": _letterhead(note.stock_branch_id),
        "embed": request.GET.get("embed") == "1",
    })


@login_required
@xframe_options_sameorigin
def statement_print(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    d_from, d_to = report_range_dates(request)
    st = ledger.statement(customer, date_from=d_from, date_to=d_to)
    return render(request, "debtors/print/statement_print.html", {
        "customer": customer, "st": st, "entries": st["entries"], "branch": None,
        "embed": request.GET.get("embed") == "1",
        "printed_by": request.user.get_username(),
    })


@login_required
def customer_image(request, pk):
    from django.http import Http404, HttpResponse
    c = Customer.objects.filter(pk=pk).only("image_bytes", "image_content_type").first()
    if not c or not c.image_bytes:
        raise Http404("No image")
    return HttpResponse(bytes(c.image_bytes),
                        content_type=c.image_content_type or "image/jpeg")


@login_required
def price_quote(request):
    """JSON: the resolved selling price for one product/pack on a customer's level.

    A proxy onto the gateway, deliberately — the level's rule and any pinned quantity
    break live in the stock system, and computing the price in JS would silently ignore
    both. The form asks the server for the same reason the in-repo app did: a price
    shown that differs from the price charged is the failure mode.
    """
    from django.http import JsonResponse

    customer = Customer.objects.filter(id=_int(request.GET.get("customer"))).first()
    try:
        quoted = get_gateway().quote(
            _int(request.GET.get("product")),
            pack_id=_int(request.GET.get("pack")) or None,
            level_id=customer.price_level_id if customer else None)
    except (StockError, StockUnavailable) as exc:
        # The form keeps whatever it already showed; it must not blank the price out.
        return JsonResponse({"price": None, "error": str(exc)}, status=200)
    return JsonResponse({
        "price": f"{quoted['price']:.4f}".rstrip("0").rstrip("."),
        "level": quoted.get("level") or "",
        "pinned": bool(quoted.get("pinned")),
    })
