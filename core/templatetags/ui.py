"""Template tags and filters, carried over from Stock AI's `inv.py`.

Only what a debtors screen actually needs — the stock-specific filters (pack maths,
movement colours, product flags) stayed behind with the catalog. What DID come across
in full is the navigation contract, because it is the standard the owner has raised
repeatedly and it does not get to drift just because the app moved:

    {% nav_href 'name' arg %}   INTO a page      — writes ?return= so Back comes back
    {% back_href default %}     the Back button  — reads it
    {% keep_return 'name' arg %} SIDEWAYS         — preserves the ORIGINAL return

Back must always return you to where you came from, including a list's search, sort,
filter and page. Never use a bare {% url %} on a navigation link. Any template using
these tags must `{% load ui %}`.
"""

import os
import urllib.parse as _urlparse
from decimal import Decimal, InvalidOperation

from django import template
from django.contrib.staticfiles import finders
from django.templatetags.static import static as _static_url
from django.urls import NoReverseMatch, reverse
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme

register = template.Library()

_TRAIL_MAX = 8  # cap so a deep drill can't grow the URL without bound


@register.simple_tag
def static_v(path):
    """Like {% static %} but appends the file's mtime as ?v= so browsers re-fetch a
    changed CSS/JS instead of serving a stale cache (no build step, no manifest)."""
    url = _static_url(path)
    fp = finders.find(path)
    try:
        ver = int(os.path.getmtime(fp))
    except (OSError, TypeError):
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}v={ver}"


# --- the drill trail ---------------------------------------------------------
def _trail_encode(label, path):
    return _urlparse.quote(label or "", safe="") + "|" + _urlparse.quote(path or "", safe="")


def _trail_decode(raw):
    label, sep, path = (raw or "").partition("|")
    if not sep:
        return None
    return (_urlparse.unquote(label), _urlparse.unquote(path))


def _trail_entries(request):
    """Parsed [(label, path)] from the repeated ?trail= params, newest last."""
    if not request:
        return []
    out = []
    for raw in request.GET.getlist("trail"):
        entry = _trail_decode(raw)
        if entry and entry[0] and entry[1]:
            out.append(entry)
    return out


def _trail_query(entries):
    return "&".join("trail=" + _trail_encode(l, p) for l, p in entries)


def _safe_local(request, url):
    return bool(url) and url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()} if request else set())


# --- navigation --------------------------------------------------------------
@register.simple_tag(takes_context=True)
def back_href(context, default, *args):
    """Resolve a Back button's target, in priority order:

    1. an explicit, same-host ``?return=`` param (set by cross-area links);
    2. the immediate breadcrumb parent (the last ?trail= entry) when drilling;
    3. ``default`` — the page's canonical parent.

    Deterministic: it goes *up* to the parent, never to the referrer. A referrer
    fallback causes bounce loops — A → B → Back → A → Back returns to B, because B is
    now the referrer.
    """
    request = context.get("request")
    if request:
        ret = request.GET.get("return")
        if _safe_local(request, ret):
            return ret
        entries = _trail_entries(request)
        if entries:
            label, path = entries[-1]
            q = _trail_query(entries[:-1])
            return path + (("?" + q) if q else "")
    try:
        return reverse(default, args=args)
    except NoReverseMatch:
        return default


@register.simple_tag(takes_context=True)
def nav_href(context, target, *args, **kwargs):
    """A link that REMEMBERS where you are, so the target's Back comes straight back.

    The other half of :func:`back_href`. Back can only return to the caller if the
    caller said where it was; relying on every author to hand-write ``?return=`` is
    exactly how Back drifted in the original app. Use this for EVERY link into another
    page and Back is correct by construction.

    Carries ``request.get_full_path()``, not just the path, so returning to a list
    restores its search, sort, filter and page — landing on page 1 of an unfiltered
    list is the same bug wearing a different hat.
    """
    try:
        url = reverse(target, args=args)
    except NoReverseMatch:
        url = target

    params = [(k, v) for k, v in kwargs.items() if v not in (None, "")]
    request = context.get("request")
    here = request.get_full_path() if request else ""
    # A self-link needs no memory — and pointing Back at the page you're on would turn
    # it into a refresh that never escapes.
    if here and here.split("?")[0] != url:
        params.append(("return", here))
    if not params:
        return url
    sep = "&" if "?" in url else "?"
    return url + sep + _urlparse.urlencode(params)


@register.simple_tag(takes_context=True)
def keep_return(context, target, *args):
    """Lateral navigation that PRESERVES the caller's ``?return=`` (and drill trail).

    For prev/next chevrons. `nav_href` here would re-point Back at the record you just
    left, so three chevrons deep would need three Backs to escape; a plain `{% url %}`
    drops the return entirely and strands Back on a bare default list.
    """
    try:
        url = reverse(target, args=args)
    except NoReverseMatch:
        url = target
    request = context.get("request")
    if not request:
        return url
    params = []
    ret = request.GET.get("return")
    if _safe_local(request, ret):
        params.append(("return", ret))
    for raw in request.GET.getlist("trail"):
        params.append(("trail", raw))
    if not params:
        return url
    sep = "&" if "?" in url else "?"
    return url + sep + _urlparse.urlencode(params)


@register.simple_tag(takes_context=True)
def with_query(context, **kwargs):
    """The current querystring with the given params set, or removed when the value is
    '' / None — preserving the rest. For in-place toggles like "show all history"."""
    request = context.get("request")
    params = request.GET.copy() if request else None
    if params is None:
        return "?"
    for k, v in kwargs.items():
        if v in ("", None):
            params.pop(k, None)
        else:
            params[k] = v
    enc = params.urlencode()
    return "?" + enc if enc else "?"


@register.simple_tag(takes_context=True)
def sort_th(context, key, label, css=""):
    """A sortable <th>: toggles ?sort/dir, shows the active arrow, preserves the rest.
    Pair the keys with `core.lists.apply_sort`'s allow-list."""
    req = context.get("request")
    cur = req.GET.get("sort") if req else None
    cur_dir = req.GET.get("dir", "asc") if req else "asc"
    new_dir = "desc" if (cur == key and cur_dir == "asc") else "asc"
    params = req.GET.copy() if req else {}
    if hasattr(params, "urlencode"):
        params["sort"] = key
        params["dir"] = new_dir
        params.pop("page", None)
        href = "?" + params.urlencode()
    else:
        href = "?sort=%s&dir=%s" % (key, new_dir)
    arrow = (" ▲" if cur_dir == "asc" else " ▼") if cur == key else ""
    return format_html(
        '<th class="{}"><a class="inline-flex items-center hover:underline '
        'cursor-pointer" href="{}">{}{}</a></th>', css, href, label, arrow)


# --- formatting --------------------------------------------------------------
@register.filter
def qty(value):
    """Trim trailing zeros: 10.000 -> '10', 1.500 -> '1.5'."""
    if value is None:
        return "—"
    try:
        d = Decimal(value)
    except (InvalidOperation, TypeError):
        return value
    s = f"{d:.3f}".rstrip("0").rstrip(".")
    return s or "0"


@register.filter
def money(value):
    if value is None:
        return "—"
    try:
        return f"{Decimal(value):,.2f}"
    except (InvalidOperation, TypeError):
        return value


@register.filter
def lookup(d, key):
    """dict.get for templates (returns empty list if absent)."""
    try:
        return d.get(key, [])
    except AttributeError:
        return []


@register.filter
def debtor_entry_label(entry_type):
    """A ledger row's type as a word — Invoice / Receipt / Credit note."""
    from debtors.enums import DebtorEntryType
    try:
        return DebtorEntryType(int(entry_type)).label
    except (TypeError, ValueError):
        return "—"


@register.filter
def invoice_status_badge(status):
    """DaisyUI badge colour for an invoice's issue state.

    An invoice awaiting stock is genuinely unfinished, not merely "pending" — it is
    absent from the customer's balance — so it reads warning, and a refusal reads
    error. Nothing about that should be subtle.
    """
    from debtors.enums import InvoiceStatus
    return {
        int(InvoiceStatus.PENDING_STOCK): "warning",
        int(InvoiceStatus.ISSUED): "success",
        int(InvoiceStatus.FAILED): "error",
    }.get(int(status or 0), "ghost")


@register.filter
def age_bucket_class(amount):
    """Tint an ageing cell: a credit reads success, anything owing reads plain."""
    try:
        value = Decimal(str(amount or 0))
    except (InvalidOperation, TypeError, ValueError):
        return ""
    if value < 0:
        return "text-success"
    return "" if value == 0 else "text-base-content"
