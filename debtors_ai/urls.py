"""Debtors AI routes.

Route NAMES are deliberately identical to the ones the in-repo debtors app used
(`customer_list`, `invoice_detail`, `statement_print`, …). The templates came across
with those names baked into every `{% nav_href %}`, and keeping them means the port is
a move rather than a rewrite — and that the two apps stay comparable if anyone diffs
them during the merge.
"""

from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path

from core import views as core_views
from debtors import views

urlpatterns = [
    path("admin/", admin.site.urls),

    # Shell
    path("login/", core_views.login_view, name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("range/", core_views.set_range, name="set_range"),
    path("stock-link/", core_views.stock_link_status, name="stock_link_status"),

    # Accounts
    path("", views.customer_list, name="customer_list"),
    path("customers/", views.customer_list, name="customer_list_alt"),
    path("customers/new/", views.customer_form, name="customer_create"),
    path("customers/<int:pk>/", views.customer_detail, name="customer_detail"),
    path("customers/<int:pk>/edit/", views.customer_form, name="customer_edit"),
    path("customers/<int:pk>/image/", views.customer_image, name="customer_image"),
    path("customers/<int:pk>/statement/", views.statement_print, name="statement_print"),

    # Invoices
    path("invoices/", views.invoice_list, name="invoice_list"),
    path("invoices/new/", views.invoice_create, name="invoice_create"),
    # Before <int:pk>, or "unissued" is parsed as an id.
    path("invoices/unissued/", views.invoice_unissued, name="invoice_unissued"),
    path("invoices/retry/", views.invoice_retry, name="invoice_retry_all"),
    path("invoices/<int:pk>/", views.invoice_detail, name="invoice_detail"),
    path("invoices/<int:pk>/retry/", views.invoice_retry, name="invoice_retry"),
    path("invoices/<int:pk>/cancel/", views.invoice_cancel, name="invoice_cancel"),
    path("invoices/<int:pk>/print/", views.invoice_print, name="invoice_print"),

    # Receipts
    path("receipts/", views.receipt_list, name="receipt_list"),
    path("receipts/new/", views.receipt_create, name="receipt_create"),
    path("receipts/<int:pk>/print/", views.receipt_print, name="receipt_print"),

    # Credit notes
    path("customer-credits/", views.customer_credit_list, name="customer_credit_list"),
    path("customer-credits/new/", views.customer_credit_create,
         name="customer_credit_create"),
    path("customer-credits/<int:pk>/print/", views.customer_credit_print,
         name="customer_credit_print"),

    path("pricing/quote/", views.price_quote, name="price_quote"),

    # Reports
    path("reports/age-analysis/", views.age_analysis_report, name="report_age_analysis"),
    path("reports/debtor-balances/", views.debtor_balances_report,
         name="report_debtor_balances"),
    path("reports/customer-ledger/", views.customer_ledger_report,
         name="report_customer_ledger"),
]
