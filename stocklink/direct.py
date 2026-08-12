"""`StockGateway` for the CENTRALIZED-database phase — in-process, no HTTP.

Not usable yet, and deliberately so: it requires the stock app to be importable, which
only happens once Debtors and Stock AI share one Django project and one database. That
is the stated destination (owner, 2026-08-12: *"it will get integrated into a shared db
as there are more apps that talk to each other"*), so the shape is written down now
while the reasoning is fresh, rather than rediscovered later.

**Switching to it is one setting:**

    STOCK_GATEWAY = "stocklink.direct.DirectStockGateway"

and every method below becomes the call the in-repo debtors app was already making
before it was split out — the bodies are given in the comments, taken from the working
code in `Stock_AI_Python/debtors/services/invoicing.py` at the time of the split.

### What the merge buys back

`issue_stock` runs **inside the caller's transaction**. That means invoice + stock
movement + COGS commit or roll back together, exactly as they did before the split — and
the whole `PENDING_STOCK` / retry machinery in `debtors.services.invoicing` becomes
belt-and-braces rather than load-bearing. Keep it (it costs nothing and it is correct),
but stop reasoning about partial failure once this gateway is live.

### What still must not change

`issue_key` stays. It is cheap, it keeps the two gateways interchangeable, and it means
a double-submitted form cannot issue stock twice even in-process.
"""

from .base import StockError, StockGateway


class DirectStockGateway(StockGateway):
    """In-process gateway. Requires `inventory` on the Python path (post-merge)."""

    def __init__(self):
        try:
            import inventory  # noqa: F401
        except ImportError as exc:                      # pragma: no cover
            raise RuntimeError(
                "DirectStockGateway needs the stock app importable in the same "
                "project — it is for the centralized-database phase. While Debtors "
                "runs standalone, use stocklink.http.HttpStockGateway."
            ) from exc

    # ------------------------------------------------------------------
    # The bodies below are one-liners against the stock services. They are written
    # out rather than left as `pass` so the merge is a mechanical job, not a design
    # exercise — every one of these existed and worked before the split.
    # ------------------------------------------------------------------

    def quote(self, product_id, *, pack_id=None, level_id=None):
        from inventory.models import PriceLevel, Product, ProductPack
        from inventory.services import pricing as pricing_service

        product = Product.objects.get(id=product_id)
        pack = ProductPack.objects.filter(id=pack_id, product=product).first() if pack_id else None
        level = (PriceLevel.objects.filter(id=level_id).first() if level_id
                 else pricing_service.default_level())
        return {"product_id": product.id, "pack_id": pack_id,
                "level": level.name if level else None,
                "level_id": level.id if level else None,
                "price": pricing_service.price_for(product, level, pack),
                "prices_include_tax": pricing_service.prices_include_tax()}

    def tax_rate(self, product_id, branch_id, on_date=None):
        from inventory.models import Product
        from inventory.services import tax as tax_service

        product = Product.objects.select_related("category").get(id=product_id)
        key = tax_service.resolve_tax_key(product)
        return {"tax_key": key,
                "rate": tax_service.effective_rate(branch_id, key, on_date)}

    def resolve_pack(self, product_id, pack_id, quantity):
        from inventory.models import Product
        from inventory.services import packs as pack_service

        return pack_service.resolve_line(
            Product.objects.get(id=product_id), pack_id, quantity)

    def current_cost(self, product_id, location_id):
        from inventory.services import costing
        return costing.current_cost(product_id, location_id)

    def prices_include_tax(self):
        from inventory.services import pricing as pricing_service
        return pricing_service.prices_include_tax()

    def issue_stock(self, issue_key, *, location_id, lines, effective_date=None,
                    reference=None, customer_ref=None, price_level_id=None, notes=None,
                    issued_by=None):
        """The merge's payoff: this runs in the CALLER'S transaction.

        `sales.create` writes the stock movements and the `Consumption` rows the sales
        journal and trade analysis read, so there is still exactly one stock document
        per invoice — the invariant the whole design rests on, whichever gateway is in
        use.
        """
        from inventory.models import Consumption, Sale
        from inventory.services import sales as sales_service
        from inventory.services.ledger import StockError as InventoryStockError

        existing = Sale.objects.filter(issue_key=str(issue_key)).first()
        if existing is not None:
            return self._response(existing)

        try:
            sale = sales_service.create(
                location_id=location_id, lines=lines, sale_date=effective_date,
                reference=reference, notes=notes, by=issued_by,
                customer_id=None, customer_order_ref=customer_ref,
                price_level_id=price_level_id)
        except InventoryStockError as exc:
            raise StockError(str(exc)) from exc

        sale.issue_key = str(issue_key)
        sale.save(update_fields=["issue_key"])
        return self._response(sale)

    @staticmethod
    def _response(sale):
        from decimal import Decimal
        from inventory.models import Consumption

        lines = [{"product_id": c.product_id, "location_id": c.location_id,
                  "quantity": c.quantity, "unit_cost": c.unit_cost,
                  "cost": c.quantity * c.unit_cost}
                 for c in Consumption.objects.filter(sale_id=sale.id)]
        return {"sale_id": sale.id, "sale_number": sale.sale_number,
                "issue_key": sale.issue_key,
                "cost_total": sum((l["cost"] for l in lines), Decimal("0")),
                "lines": lines}
