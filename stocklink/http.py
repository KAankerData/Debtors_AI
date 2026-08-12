"""`StockGateway` over Stock AI's `/api/v1/` — the separate-database phase.

Uses `urllib` from the standard library rather than `requests`. This service's whole
dependency list is Django plus a test runner, and one JSON client over a known-good
endpoint does not justify adding a package that then has to be tracked, pinned and
security-patched in two repos.

**The error split is the important part.** `StockError` means the stock system said no
and will say no again; `StockUnavailable` means we do not know what happened. A timeout
is emphatically the second: the stock may well have moved. Callers must leave the
invoice `PENDING_STOCK` and retry with the same `issue_key`.
"""

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings

from .base import StockError, StockGateway, StockUnavailable, dec

log = logging.getLogger("stocklink")

# A read is cheap to retry and a caller is waiting; a write is idempotent, so a longer
# wait beats an ambiguous timeout that forces a retry cycle.
READ_TIMEOUT = 10
WRITE_TIMEOUT = 30


class HttpStockGateway(StockGateway):

    def __init__(self, base_url=None, token=None):
        self.base_url = (base_url or settings.STOCK_API_BASE_URL).rstrip("/") + "/"
        self.token = token or settings.STOCK_API_TOKEN

    # ------------------------------------------------------------------
    def _call(self, path, *, params=None, payload=None, timeout=None):
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v not in (None, "")}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)

        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            url, data=data, method="POST" if payload is not None else "GET")
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")

        try:
            with urllib.request.urlopen(
                    request, timeout=timeout or READ_TIMEOUT) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            body = {}
            try:
                body = json.loads(exc.read() or b"{}")
            except ValueError:
                pass
            message = (body.get("error") or {}).get("message") or exc.reason
            code = (body.get("error") or {}).get("code") or ""

            # 4xx is an answer: the stock system understood and refused. 5xx is not —
            # it may have half-happened, so it is treated as unavailable and retried.
            if exc.code in (401, 403):
                raise StockUnavailable(
                    f"Stock AI rejected our credentials ({exc.code}). "
                    f"Check STOCK_API_TOKEN.") from exc
            if 400 <= exc.code < 500:
                raise StockError(message) from exc
            log.warning("Stock AI %s on %s: %s", exc.code, path, message)
            raise StockUnavailable(f"Stock AI error {exc.code}: {message}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Never downgrade this to "it didn't happen" — see the module docstring.
            log.warning("Stock AI unreachable on %s: %s", path, exc)
            raise StockUnavailable(f"Stock AI is unreachable: {exc}") from exc
        except ValueError as exc:
            raise StockUnavailable(f"Stock AI returned malformed JSON: {exc}") from exc

    # --- reference reads ----------------------------------------------
    @staticmethod
    def _product(row):
        row = dict(row)
        row["unit_price"] = dec(row.get("unit_price"), 0)
        for pack in row.get("packs", []):
            pack["base_units"] = dec(pack.get("base_units"), 1)
        return row

    def products(self, *, q=None, sellable=False, page=1, page_size=200):
        payload = self._call("catalog/products", params={
            "q": q, "sellable": "1" if sellable else None,
            "page": page, "page_size": page_size})
        return [self._product(r) for r in payload.get("results", [])]

    def product(self, product_id):
        return self._product(self._call(f"catalog/products/{int(product_id)}"))

    def locations(self):
        return self._call("catalog/locations").get("results", [])

    def letterhead(self, branch_id):
        return self._call(f"catalog/branches/{int(branch_id)}/letterhead")

    def price_levels(self):
        rows = self._call("pricing/levels").get("results", [])
        for row in rows:
            row["discount_pct"] = dec(row.get("discount_pct"), 0)
        return rows

    def prices_include_tax(self):
        return bool(self._call("pricing/convention").get("prices_include_tax"))

    # --- computed reads -----------------------------------------------
    def quote(self, product_id, *, pack_id=None, level_id=None):
        row = self._call("pricing/quote", params={
            "product": product_id, "pack": pack_id, "level": level_id})
        row["price"] = dec(row.get("price"), 0)
        return row

    def tax_rate(self, product_id, branch_id, on_date=None):
        row = self._call("tax/rate", params={
            "product": product_id, "branch": branch_id,
            "date": on_date.isoformat() if on_date else None})
        row["rate"] = dec(row.get("rate"), 0)
        return row

    def resolve_pack(self, product_id, pack_id, quantity):
        row = self._call("packs/resolve", params={
            "product": product_id, "pack": pack_id, "qty": str(quantity)})
        row["base_qty"] = dec(row.get("base_qty"), 0)
        row["pack_size"] = dec(row.get("pack_size"), 1)
        return row

    def current_cost(self, product_id, location_id):
        return dec(self._call("costing/current", params={
            "product": product_id, "location": location_id}).get("unit_cost"), 0)

    # --- writes --------------------------------------------------------
    @staticmethod
    def _wire_lines(lines):
        out = []
        for line in lines:
            out.append({
                "product_id": int(line["product_id"]),
                "quantity": str(line["quantity"]),
                "unit_price": (None if line.get("unit_price") in (None, "")
                               else str(line["unit_price"])),
                "pack_id": line.get("pack_id") or None,
            })
        return out

    def issue_stock(self, issue_key, *, location_id, lines, effective_date=None,
                    reference=None, customer_ref=None, price_level_id=None, notes=None,
                    issued_by=None):
        payload = self._call("stock/issue", timeout=WRITE_TIMEOUT, payload={
            "issue_key": str(issue_key),
            "location_id": int(location_id),
            "lines": self._wire_lines(lines),
            "effective_date": effective_date.isoformat() if effective_date else None,
            "reference": reference,
            "customer_ref": customer_ref,
            "price_level_id": price_level_id,
            "notes": notes,
            "issued_by": issued_by,
        })
        payload["cost_total"] = dec(payload.get("cost_total"), 0)
        for line in payload.get("lines", []):
            line["quantity"] = dec(line.get("quantity"), 0)
            line["unit_cost"] = dec(line.get("unit_cost"), 0)
            line["cost"] = dec(line.get("cost"), 0)
        return payload

    def return_stock(self, issue_key, *, location_id, lines, effective_date=None,
                     reference=None):
        return self._call("stock/return", timeout=WRITE_TIMEOUT, payload={
            "issue_key": str(issue_key),
            "location_id": int(location_id),
            "lines": self._wire_lines(lines),
            "effective_date": effective_date.isoformat() if effective_date else None,
            "reference": reference,
        })

    def whoami(self):
        return self._call("whoami")
