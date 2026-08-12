"""The ONE seam between Debtors and the stock system.

Nothing in the debtors domain talks to Stock AI directly — it asks a `StockGateway`.
That indirection exists for a specific, dated reason (owner, 2026-08-12):

> "the db can be standalone for this. However, it will get integrated into a shared db
>  as there are more apps that talk to each other so a centralized db will do the job."

So the separate database is a **phase**, not the destination, and this interface is what
makes the phase reversible:

    now    HttpStockGateway    → calls Stock AI's /api/v1/ with a bearer token
    later  DirectStockGateway  → imports inventory.services, same process, same
                                 transaction, once both apps share one database
    tests  FakeStockGateway    → in-memory, so the suite never needs a live server

Swapping them is one setting (`STOCK_GATEWAY`). If any domain code imports `requests`,
or an HTTP URL, or `inventory.*` directly, that reversibility is gone — which is the
whole reason this module is small and boring.

**Everything decimal crosses this boundary as `Decimal`, never `float`.** The HTTP
implementation parses strings straight to Decimal for the same reason the API emits
strings: an IEEE double is how a penny goes missing between two systems.
"""

from decimal import Decimal


class StockError(Exception):
    """The stock system refused the operation, for a reason worth showing a user.

    A closed financial period, an unknown product, an empty line set. Distinct from
    `StockUnavailable`: this one will fail again if retried unchanged.
    """


class StockUnavailable(Exception):
    """The stock system could not be reached, or failed in a way that may be transient.

    The caller must NOT treat this as "the stock did not move" — a timeout tells you
    nothing. Leave the invoice `PENDING_STOCK` and retry with the same `issue_key`;
    idempotency on the stock side is what makes that safe.
    """


class StockGateway:
    """What Debtors needs from the stock system. Implementations must not add to it.

    Kept deliberately narrow: every method here is a place the two systems are coupled,
    and the list is the honest inventory of that coupling. Adding a method is a design
    decision, not a convenience.
    """

    # --- reference reads (safe to cache in memory; NEVER in debtors tables) ---
    def products(self, *, q=None, sellable=False, page=1, page_size=200):
        """`[{id, sku, name, unit_label, is_sellable, is_recipe, tax_key, unit_price,
        packs:[{id, name, base_units, can_sell, label}]}]`.

        Caching these in a debtors *table* would leave two product catalogs in one
        database at the merge, with no clean reconciliation. Memory or a cache
        backend only — see the design doc §0 rule 2.
        """
        raise NotImplementedError

    def product(self, product_id):
        raise NotImplementedError

    def locations(self):
        """`[{id, name, full_name, branch:{id, name}}]`."""
        raise NotImplementedError

    def letterhead(self, branch_id):
        """Branch identity for the printed invoice: name, address, logo."""
        raise NotImplementedError

    def price_levels(self):
        """`[{id, name, code, discount_pct, is_default}]`."""
        raise NotImplementedError

    def prices_include_tax(self):
        """The team's capture convention. Snapshotted onto every invoice at capture."""
        raise NotImplementedError

    # --- computed reads (one implementation, and it is NOT here) ---
    def quote(self, product_id, *, pack_id=None, level_id=None):
        """The selling price for a product/pack on a level: `{price, level, pinned}`.

        Never reimplement this locally. The level's rule and any pinned quantity break
        live in the stock system, and a second implementation is how the price shown
        starts disagreeing with the price charged.
        """
        raise NotImplementedError

    def tax_rate(self, product_id, branch_id, on_date=None):
        """`{tax_key, rate}` — the effective-dated rate. Snapshotted onto the line."""
        raise NotImplementedError

    def resolve_pack(self, product_id, pack_id, quantity):
        """`{base_qty, pack_id, pack_size, pack_label}` — pack entry → base units."""
        raise NotImplementedError

    def current_cost(self, product_id, location_id):
        """What one base unit costs right now, for a return's COGS."""
        raise NotImplementedError

    # --- writes (idempotent on issue_key) ---
    def issue_stock(self, issue_key, *, location_id, lines, effective_date=None,
                    reference=None, customer_ref=None, price_level_id=None, notes=None,
                    issued_by=None):
        """Move the stock for an invoice. **Must be idempotent on `issue_key`.**

        `lines` are `{product_id, quantity, unit_price, pack_id}`. Returns
        `{sale_id, sale_number, cost_total, lines:[{product_id, quantity, unit_cost,
        cost}]}` — the COGS the debtors profitability report needs.

        Raises `StockError` when the stock system refuses (retrying unchanged will
        fail again) and `StockUnavailable` when it could not be reached (retry with
        the SAME key).
        """
        raise NotImplementedError

    def return_stock(self, issue_key, *, location_id, lines, effective_date=None,
                     reference=None):
        """Put returned goods back, for a RETURN_TO_STOCK credit note. Idempotent."""
        raise NotImplementedError

    # --- diagnostics ---
    def whoami(self):
        """`{team_id, team, prices_include_tax}` — proves the link is configured."""
        raise NotImplementedError


def dec(value, default=None):
    """Parse a wire value to Decimal. Strings in, Decimals out, floats never."""
    if value is None or value == "":
        return default
    return Decimal(str(value))


def get_gateway():
    """The configured gateway, instantiated. Import this, not an implementation."""
    from django.conf import settings
    from django.utils.module_loading import import_string

    path = getattr(settings, "STOCK_GATEWAY",
                   "stocklink.http.HttpStockGateway")
    return import_string(path)()
