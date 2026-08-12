"""Context every page needs."""

from core.lists import report_range_dates


def report_range(request):
    """The top-bar From/To, so the date inputs render with the active range."""
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    d_from, d_to = report_range_dates(request)
    return {"report_from": d_from, "report_to": d_to}


def unissued_banner(request):
    """How many invoices are written but whose stock never confirmed.

    These are deliberately absent from every balance, statement and age analysis — the
    customer does not owe goods that never left — which means nothing else on any screen
    would ever mention them. Without this count they are invisible, and invisible is how
    a dropped connection becomes a month-end that doesn't add up. Hence a standing
    banner rather than a page someone has to think to visit.

    Cheap: one COUNT on an indexed column, and normally zero.
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {}
    from debtors.services.ledger import unissued
    return {"unissued_count": unissued().count()}
