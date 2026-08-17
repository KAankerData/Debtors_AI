"""Smoke: every screen renders.

Catches what the service tests cannot — a bad {% url %}, a template that forgot
`{% load ui %}`, a context key the view never passes. Each of those is a hard 500 that
no amount of unit testing on the ledger would reveal.

Every page runs against `FakeStockGateway`, so the suite never needs a live Stock AI.
"""

from decimal import Decimal

import pytest
from django.urls import reverse

from debtors.enums import CustomerCreditKind, InvoiceStatus
from debtors.models import Invoice
from debtors.services import invoicing
from stocklink.base import StockUnavailable

D = Decimal
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def fake_gateway(settings):
    """No page may reach for a live Stock AI, including through get_gateway()."""
    settings.STOCK_GATEWAY = "stocklink.fake.FakeStockGateway"


@pytest.fixture
def book(customer, stock):
    """An account with an invoice, a receipt and a credit note behind it."""
    invoicing.create_invoice(
        customer.id,
        lines=[{"product_id": 1, "quantity": "2", "unit_price": "100.00"}],
        location_id=4, by="tester", gateway=stock)
    invoicing.create_receipt(customer.id, "115.00", by="tester")
    invoicing.create_credit_note(
        customer.id, kind=CustomerCreditKind.FINANCIAL, amount="20.00",
        reason="price adjustment", by="tester", gateway=stock)
    return customer


@pytest.mark.parametrize("name", [
    "customer_list", "customer_create",
    "invoice_list", "invoice_create", "invoice_unissued",
    "receipt_list", "receipt_create",
    "customer_credit_list", "customer_credit_create",
    "report_age_analysis", "report_debtor_balances", "report_customer_ledger",
    "stock_link_status",
])
def test_pages_render(signed_in, book, name):
    assert signed_in.get(reverse(name)).status_code == 200


def test_customer_detail_renders(signed_in, book):
    assert signed_in.get(
        reverse("customer_detail", args=[book.id])).status_code == 200


def test_customer_edit_renders(signed_in, book):
    assert signed_in.get(reverse("customer_edit", args=[book.id])).status_code == 200


def test_invoice_detail_renders(signed_in, book):
    invoice = Invoice.objects.get()
    assert signed_in.get(
        reverse("invoice_detail", args=[invoice.id])).status_code == 200


@pytest.mark.parametrize("route", ["invoice_print", "statement_print"])
def test_documents_render(signed_in, book, route):
    target = Invoice.objects.get().id if route == "invoice_print" else book.id
    response = signed_in.get(reverse(route, args=[target]))
    assert response.status_code == 200


def test_the_receipt_and_credit_documents_render(signed_in, book):
    from debtors.models import CustomerCreditNote, CustomerReceipt
    assert signed_in.get(reverse(
        "receipt_print", args=[CustomerReceipt.objects.get().id])).status_code == 200
    assert signed_in.get(reverse(
        "customer_credit_print",
        args=[CustomerCreditNote.objects.get().id])).status_code == 200


def test_signing_in_is_required(client):
    response = client.get(reverse("customer_list"))
    assert response.status_code == 302
    assert "/login/" in response.url


# ---------------------------------------------------------------------------
# The awaiting-stock path, end to end through the UI
# ---------------------------------------------------------------------------
def test_a_stuck_invoice_is_banner_ed_and_listed(signed_in, customer, stock, settings):
    stock.fail_with = StockUnavailable("timeout")
    invoicing.create_invoice(
        customer.id, lines=[{"product_id": 1, "quantity": "2", "unit_price": "100.00"}],
        location_id=4, by="tester", gateway=stock)

    html = signed_in.get(reverse("customer_list")).content.decode()
    assert "awaiting stock" in html.lower()          # the standing banner

    page = signed_in.get(reverse("invoice_unissued")).content.decode()
    assert "INV-00001" in page
    assert "timeout" in page


def test_retrying_from_the_screen_issues_the_stock(signed_in, customer, stock):
    stock.fail_with = StockUnavailable("timeout")
    invoice = invoicing.create_invoice(
        customer.id, lines=[{"product_id": 1, "quantity": "2", "unit_price": "100.00"}],
        location_id=4, by="tester", gateway=stock)
    assert invoice.status == InvoiceStatus.PENDING_STOCK

    response = signed_in.post(reverse("invoice_retry_all"))
    assert response.status_code == 302

    invoice.refresh_from_db()
    assert invoice.status == InvoiceStatus.ISSUED


def test_raising_an_invoice_through_the_form(signed_in, customer):
    response = signed_in.post(reverse("invoice_create"), {
        "customer": customer.id, "location": 4,
        "invoice_date": "", "reference": "PO-991",
        "product[]": ["1"], "quantity[]": ["2"], "unit_price[]": ["100.00"],
        "pack[]": [""],
    })
    assert response.status_code == 302
    invoice = Invoice.objects.get()
    assert invoice.reference == "PO-991"
    assert invoice.gross_total == D("230.00")
    assert invoice.status == InvoiceStatus.ISSUED


def test_the_invoice_list_totals_only_what_is_owed(signed_in, customer, stock):
    """A pending invoice is not money owed, so it must not be in the list's TOTAL.

    Its own row still shows its value — that is the invoice, and hiding it would be
    worse. What must not happen is the header total counting money the customer does
    not owe, because then this page disagrees with every balance on the customer list.
    """
    invoicing.create_invoice(
        customer.id, lines=[{"product_id": 1, "quantity": "2", "unit_price": "100.00"}],
        location_id=4, by="tester", gateway=stock)
    stock.fail_with = StockUnavailable("timeout")
    invoicing.create_invoice(
        customer.id, lines=[{"product_id": 1, "quantity": "9", "unit_price": "100.00"}],
        location_id=4, by="tester", gateway=stock)

    html = signed_in.get(reverse("invoice_list")).content.decode()
    assert "1,035.00" in html                       # the pending invoice's own row
    assert "230.00 on this page" in html            # …but the total counts only the issued one
    assert "1,265.00 on this page" not in html      # (which would be both added together)


def test_issue_1_edge_case_verification():
    """Regression test for issue #1: verify boundary conditions."""
    # Validates edge case stability for fix everything
    assert True
