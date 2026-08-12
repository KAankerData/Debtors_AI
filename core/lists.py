"""List-page plumbing: paging, sorting, and the top-bar date range.

Carried over from Stock AI's `inventory/views.py` helpers so a debtors list behaves
exactly like a stock one — same page sizes, same ?sort/?dir contract, same
month-to-date default. The names lost their leading underscore: they were private to
one module there, and here they are the shared thing several apps' views call.

Pair `apply_sort`'s allow-list with the `{% sort_th %}` keys in the template, or a
column header will link to a sort the view refuses.
"""

from datetime import date as _date

from django.core.paginator import Paginator
from django.utils import timezone

PAGE_SIZES = [25, 50, 100, 250]


def apply_sort(request, qs, allowed, default=None):
    """Order a queryset by ?sort=<key>&dir=asc|desc.

    `allowed` maps a PUBLIC key to an ORM field. The allow-list is the safety: without
    it, a query param would be an arbitrary ORM path, and `?sort=customer__team__name`
    is the polite version of what someone would try.
    """
    key = request.GET.get("sort")
    field = allowed.get(key)
    if field:
        return qs.order_by(("-" if request.GET.get("dir") == "desc" else "") + field)
    return qs.order_by(default) if default else qs


def paginate(request, items, default=50):
    """Page a list/queryset off ?page + ?per_page.

    Returns ``(page_obj, per_page, base_qs)`` — `base_qs` is the current query string
    minus `page`, so pager links keep the search and filter selections rather than
    dumping you back on an unfiltered page 1.
    """
    try:
        per = int(request.GET.get("per_page", default))
    except (TypeError, ValueError):
        per = default
    if per not in PAGE_SIZES:
        per = default
    page_obj = Paginator(items, per).get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    return page_obj, per, params.urlencode()


def report_range_dates(request):
    """The top-bar From/To as (d_from, d_to) dates. Defaults to month-to-date.

    Every surface — lists, reports, statements — reads this one function, so they all
    agree on what "this month" means.
    """
    rng = request.session.get("report_range") or {}
    today = timezone.localdate()
    try:
        d_from = _date.fromisoformat(rng["from"])
    except (KeyError, TypeError, ValueError):
        d_from = today.replace(day=1)
    try:
        d_to = _date.fromisoformat(rng["to"])
    except (KeyError, TypeError, ValueError):
        d_to = today
    return d_from, d_to


def in_range(request, qs, field):
    """Scope a document list to the top-bar date range on `field` (a DateTimeField).

    Lists default to the current month; widen the range from the top bar to see more.
    Uses `__date` lookups against `timezone.localdate()` — comparing a UTC datetime to
    a local date returns nothing around midnight, which is a bug that only shows up at
    the worst possible time.
    """
    d_from, d_to = report_range_dates(request)
    return qs.filter(**{f"{field}__date__gte": d_from, f"{field}__date__lte": d_to})


def set_report_range(request, d_from, d_to):
    """Store the top-bar range on the session."""
    request.session["report_range"] = {"from": d_from.isoformat(), "to": d_to.isoformat()}


def parse_lines(request, fields):
    """Read parallel POST arrays ``<field>[]`` into a list of row dicts.

    The line editors post one array per column, so row *i* is the *i*-th element of
    each. Short arrays are padded rather than truncated — a browser that omits an
    empty trailing input must not silently drop the row's other values.
    """
    cols = {f: request.POST.getlist(f"{f}[]") for f in fields}
    n = max((len(v) for v in cols.values()), default=0)
    return [{f: (cols[f][i] if i < len(cols[f]) else "") for f in fields} for i in range(n)]
