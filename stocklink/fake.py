"""An in-memory `StockGateway` for tests and for running the UI with no Stock AI.

The debtors test suite must not need a live Stock AI on localhost:8000 — a suite that
does is a suite the receiving developer will not run. This implementation holds a small
catalog in memory and behaves like the real thing in the ways the domain depends on:

* it is **idempotent on `issue_key`**, so the retry logic is genuinely exercised rather
  than assumed;
* it records what it was asked to do, so a test can assert the stock call was made with
  the right lines;
* it can be told to fail (`fail_with`) so the `PENDING_STOCK` path is tested for real.

Set `STOCK_GATEWAY = "stocklink.fake.FakeStockGateway"` to click around the UI without
Stock AI running.
"""

from decimal import Decimal
from itertools import count

from .base import StockError, StockGateway, StockUnavailable

D = Decimal


def _pack(pack_id, name, base_units, can_sell=True):
    return {"id": pack_id, "name": name, "base_units": D(str(base_units)),
            "can_sell": can_sell, "is_default": False,
            "label": f"{name} — {base_units}"}


DEFAULT_CATALOG = [
    {"id": 1, "sku": "BV-008", "name": "House Merlot 750 ml", "unit_label": "ml",
     "is_sellable": True, "is_recipe": False, "is_active": True, "tax_key": 1,
     "unit_price": D("75.25"),
     "packs": [_pack(11, "Bottle", 1), _pack(12, "Case 6", 6)]},
    {"id": 2, "sku": "PZ-003", "name": "Hawaiian Pizza", "unit_label": "ea",
     "is_sellable": True, "is_recipe": True, "is_active": True, "tax_key": 1,
     "unit_price": D("85.15"), "packs": [_pack(21, "Each", 1)]},
    {"id": 3, "sku": "GR-003", "name": "Chicken Wings (6)", "unit_label": "ea",
     "is_sellable": True, "is_recipe": False, "is_active": True, "tax_key": 1,
     "unit_price": D("69.65"), "packs": [_pack(31, "Each", 1)]},
]

DEFAULT_LOCATIONS = [
    {"id": 4, "name": "Bar Main", "full_name": "Bar Main", "branch": {"id": 1, "name": "Tony's Roma"}},
    {"id": 5, "name": "Kitchen", "full_name": "Kitchen", "branch": {"id": 1, "name": "Tony's Roma"}},
]

DEFAULT_LEVELS = [
    {"id": 1, "name": "Retail", "code": "RET", "discount_pct": D("0"), "is_default": True},
    {"id": 2, "name": "Wholesale", "code": "WHS", "discount_pct": D("15"), "is_default": False},
]


class FakeStockGateway(StockGateway):

    def __init__(self, *, catalog=None, locations=None, levels=None,
                 tax_rate=D("15"), include_tax=False, unit_cost=D("10")):
        self.catalog = list(catalog if catalog is not None else DEFAULT_CATALOG)
        self._locations = list(locations if locations is not None else DEFAULT_LOCATIONS)
        self._levels = list(levels if levels is not None else DEFAULT_LEVELS)
        self._tax_rate = D(tax_rate)
        self._include_tax = include_tax
        self._unit_cost = D(unit_cost)

        # Idempotency store — the thing this fake exists to model faithfully.
        self.issued = {}          # issue_key -> response
        self.returned = {}
        self.calls = []           # every write, in order, for assertions
        self._numbers = count(1)
        # Set to a StockError/StockUnavailable instance to make the next write fail.
        self.fail_with = None

    # --- reference reads ----------------------------------------------
    def products(self, *, q=None, sellable=False, page=1, page_size=200):
        rows = self.catalog
        if sellable:
            rows = [r for r in rows if r["is_sellable"]]
        if q:
            needle = q.lower()
            rows = [r for r in rows
                    if needle in r["name"].lower() or needle in r["sku"].lower()]
        return [dict(r) for r in rows[(page - 1) * page_size: page * page_size]]

    def product(self, product_id):
        for row in self.catalog:
            if row["id"] == int(product_id):
                return dict(row)
        raise StockError(f"No such product: {product_id}")

    def locations(self):
        return [dict(l) for l in self._locations]

    def letterhead(self, branch_id):
        return {"id": branch_id, "name": "Tony's Roma", "address": "1 Test Street",
                "postal_address": None, "phone": None, "email": None,
                "has_logo": False, "logo_url": None}

    def price_levels(self):
        return [dict(l) for l in self._levels]

    def prices_include_tax(self):
        return self._include_tax

    # --- computed reads -----------------------------------------------
    def _pack_of(self, product, pack_id):
        for pack in product["packs"]:
            if pack["id"] == int(pack_id):
                return pack
        return None

    def quote(self, product_id, *, pack_id=None, level_id=None):
        product = self.product(product_id)
        level = next((l for l in self._levels if l["id"] == int(level_id)), None) \
            if level_id else next((l for l in self._levels if l["is_default"]), None)
        price = product["unit_price"]
        if level and level["discount_pct"]:
            price = price * (D("100") - level["discount_pct"]) / D("100")
        if pack_id:
            pack = self._pack_of(product, pack_id)
            if pack:
                price = price * pack["base_units"]
        return {"product_id": product["id"], "pack_id": pack_id,
                "level": level["name"] if level else None,
                "level_id": level["id"] if level else None,
                "price": price.quantize(D("0.01")), "pinned": False,
                "prices_include_tax": self._include_tax}

    def tax_rate(self, product_id, branch_id, on_date=None):
        return {"tax_key": self.product(product_id)["tax_key"], "rate": self._tax_rate}

    def resolve_pack(self, product_id, pack_id, quantity):
        product = self.product(product_id)
        entered = D(str(quantity))
        pack = self._pack_of(product, pack_id) if pack_id else None
        if pack:
            return {"base_qty": entered * pack["base_units"], "pack_id": pack["id"],
                    "pack_size": pack["base_units"], "pack_label": pack["name"]}
        return {"base_qty": entered, "pack_id": None, "pack_size": D("1"),
                "pack_label": product["unit_label"]}

    def current_cost(self, product_id, location_id):
        return self._unit_cost

    # --- writes --------------------------------------------------------
    def _maybe_fail(self):
        if self.fail_with is not None:
            failure, self.fail_with = self.fail_with, None
            raise failure

    def issue_stock(self, issue_key, *, location_id, lines, effective_date=None,
                    reference=None, customer_ref=None, price_level_id=None, notes=None,
                    issued_by=None):
        key = str(issue_key)
        if key in self.issued:
            return dict(self.issued[key])          # replay, exactly like the real one
        self._maybe_fail()

        out_lines, total = [], D("0")
        for line in lines:
            resolved = self.resolve_pack(
                line["product_id"], line.get("pack_id"), line["quantity"])
            cost = (resolved["base_qty"] * self._unit_cost).quantize(D("0.01"))
            out_lines.append({"product_id": int(line["product_id"]),
                              "location_id": int(location_id),
                              "quantity": resolved["base_qty"],
                              "unit_cost": self._unit_cost, "cost": cost})
            total += cost

        number = f"SALE-{next(self._numbers):05d}"
        response = {"sale_id": len(self.issued) + 1, "sale_number": number,
                    "issue_key": key, "cost_total": total, "lines": out_lines}
        self.issued[key] = response
        self.calls.append(("issue", key, location_id, list(lines)))
        return dict(response)

    def return_stock(self, issue_key, *, location_id, lines, effective_date=None,
                     reference=None):
        key = str(issue_key)
        if key in self.returned:
            return {**self.returned[key], "replayed": True}
        self._maybe_fail()
        response = {"reference": reference or key[:32], "issue_key": key,
                    "replayed": False,
                    "lines": [{"product_id": int(l["product_id"]),
                               "base_qty": self.resolve_pack(
                                   l["product_id"], l.get("pack_id"),
                                   l["quantity"])["base_qty"],
                               "unit_cost": self._unit_cost} for l in lines]}
        self.returned[key] = response
        self.calls.append(("return", key, location_id, list(lines)))
        return dict(response)

    def whoami(self):
        return {"team_id": 1, "team": "Tony's Roma",
                "prices_include_tax": self._include_tax}
