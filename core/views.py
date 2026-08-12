"""Shell views: sign-in and the top-bar date range."""

from datetime import date

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .lists import set_report_range


def login_view(request):
    if request.user.is_authenticated:
        return redirect("customer_list")
    if request.method == "POST":
        user = authenticate(request,
                            username=request.POST.get("username", "").strip(),
                            password=request.POST.get("password", ""))
        if user is None:
            messages.error(request, "That username and password don't match.")
        elif not user.is_active:
            messages.error(request, "That account is not active.")
        else:
            login(request, user)
            return redirect(request.GET.get("next") or "customer_list")
    return render(request, "core/login.html")


@require_POST
def set_range(request):
    """Set the top-bar From/To. Every list and report reads it."""
    def parse(key, fallback):
        try:
            return date.fromisoformat(request.POST.get(key, ""))
        except (TypeError, ValueError):
            return fallback

    from .lists import report_range_dates
    current_from, current_to = report_range_dates(request)
    d_from, d_to = parse("from", current_from), parse("to", current_to)
    # A backwards range silently returns nothing, which reads as "no data" rather than
    # "you typed it the wrong way round". Swap it and say so.
    if d_from > d_to:
        d_from, d_to = d_to, d_from
        messages.info(request, "Those dates were the wrong way round — I've swapped them.")
    set_report_range(request, d_from, d_to)
    return redirect(request.POST.get("next") or "customer_list")


@login_required
def stock_link_status(request):
    """Is the link to Stock AI up, and what is it bound to?

    The first question anyone asks when an invoice sticks, and it needs answering
    without a terminal. Shows which gateway is configured — which is also how you can
    tell at a glance whether this instance is talking over HTTP or running against a
    centralized database.
    """
    from django.conf import settings
    from debtors.services.ledger import unissued
    from stocklink.base import StockError, StockUnavailable, get_gateway

    gateway = get_gateway()
    info, error = None, None
    try:
        info = gateway.whoami()
    except (StockError, StockUnavailable) as exc:
        error = str(exc)

    return render(request, "core/stock_link.html", {
        "gateway_path": getattr(settings, "STOCK_GATEWAY", ""),
        "base_url": getattr(settings, "STOCK_API_BASE_URL", ""),
        "has_token": bool(getattr(settings, "STOCK_API_TOKEN", "")),
        "info": info, "error": error,
        "unissued_count": unissued().count(),
    })
