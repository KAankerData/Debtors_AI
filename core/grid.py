"""Config builder for the shared drag-to-group report grid.

Every tabular report renders through one component (``_group_grid.html``): a
DevExpress-style group panel (drag column headers in to group, chips re-order /
remove), a Tabulator grid with per-group sub-totals + footer grand totals, and an
optional right-hand document-preview pane. A report view describes its columns
with :func:`col`, bundles them with :func:`grid_config`, and passes flat
JSON-serialisable row dicts — all grouping / totalling happens client-side.

The user's grouping choice is remembered per report (localStorage, keyed on the
config ``key``), so each report opens the way that user last arranged it.
"""


def col(field, title, *, kind="text", group=None, width=None, min_width=None,
        grow=None, total=False, sort_field=None, sub=None):
    """One grid column.

    kind ∈ ``text | money | qty | int | pct | packqty`` (numeric kinds right-align
    and sort numerically; ``packqty`` is a pack-aware quantity STRING — "9 Bottles
    + 475 ml", from packs.format_stock honouring the branch's stock display mode —
    right-aligned and sorted via its numeric ``sort_field``). ``group`` is the
    friendly label that makes the column draggable
    into the group panel — only categorical columns should carry it, so the
    numeric columns always stay visible and absorb the width (the grid never
    resizes as you re-group). ``total=True`` pins the column right at a fixed
    width and sums it on every group row and in the footer. ``sort_field`` names
    a hidden row key to sort by instead of the display value (e.g. an ISO date
    behind a pretty one). ``sub`` names a row key shown beside the group value
    when grouped by this column (e.g. the product name beside its SKU)."""
    c = {"field": field, "title": title, "kind": kind, "total": bool(total)}
    if group:
        c["group"] = group
    if sub:
        c["sub"] = sub
    if width:
        c["width"] = width
    if min_width:
        c["minWidth"] = min_width
    if grow is not None:
        c["grow"] = grow
    if sort_field:
        c["sortField"] = sort_field
    return c


def grid_config(key, columns, group_by=(), preview=None,
                placeholder="Nothing in this range.", height="68vh"):
    """The component's config object.

    ``key`` scopes the remembered grouping (localStorage). ``group_by`` is the
    default grouping for first-time visitors. ``preview`` (optional) wires the
    document pane: ``dict(kind=..., group_field=..., id_field=..., title=...,
    hint=...)`` — clicking a group row of ``group_field`` fetches
    ``/reports/preview/<kind>/<row[id_field]>/`` into the pane. Total columns
    must be the last (rightmost) columns so group sub-totals align under them."""
    return {"key": key, "columns": columns, "groupBy": list(group_by),
            "preview": preview, "placeholder": placeholder, "height": height}
