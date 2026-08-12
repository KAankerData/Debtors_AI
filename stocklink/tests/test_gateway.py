"""The stock gateway — the one seam between Debtors and the stock system.

Most of this runs against `FakeStockGateway`, on purpose: a debtors test suite that
needs a live Stock AI on localhost is a suite the next developer will not run.

The last section is different. `test_live_*` are marked `integration` and skipped
unless `STOCK_API_TOKEN` is set — they are what proves the fake has not drifted from
the real API. Run them after any change to either side:

    STOCK_API_TOKEN=stk_... python -m pytest -m integration
"""

import os
from decimal import Decimal

import pytest

from stocklink.base import StockError, StockUnavailable, get_gateway
from stocklink.fake import FakeStockGateway

D = Decimal


@pytest.fixture
def stock():
    return FakeStockGateway()


# ---------------------------------------------------------------------------
# Reference reads
# ---------------------------------------------------------------------------
def test_products_come_back_with_packs_and_decimal_prices(stock):
    rows = stock.products()
    assert rows
    row = rows[0]
    assert isinstance(row["unit_price"], Decimal)
    assert all(isinstance(p["base_units"], Decimal) for p in row["packs"])


def test_products_can_be_filtered(stock):
    assert [r["sku"] for r in stock.products(q="merlot")] == ["BV-008"]
    assert stock.products(q="nothing-matches") == []


def test_an_unknown_product_is_a_stock_error(stock):
    with pytest.raises(StockError):
        stock.product(9999)


# ---------------------------------------------------------------------------
# Computed reads — never reimplement these locally
# ---------------------------------------------------------------------------
def test_the_quote_applies_the_level_discount(stock):
    retail = stock.quote(1)                      # Retail, 0%
    wholesale = stock.quote(1, level_id=2)       # Wholesale, 15%
    assert retail["price"] == D("75.25")
    assert wholesale["price"] == D("63.96")
    assert wholesale["level"] == "Wholesale"


def test_pack_resolution_converts_to_base_units(stock):
    resolved = stock.resolve_pack(1, 12, "3")    # 3 × Case 6
    assert resolved["base_qty"] == D("18")
    assert resolved["pack_label"] == "Case 6"


def test_resolution_without_a_pack_is_already_in_base_units(stock):
    resolved = stock.resolve_pack(1, None, "5")
    assert resolved["base_qty"] == D("5")
    assert resolved["pack_size"] == D("1")


# ---------------------------------------------------------------------------
# Issuing stock — the idempotency contract
# ---------------------------------------------------------------------------
def _lines():
    return [{"product_id": 1, "quantity": "2", "unit_price": "75.25", "pack_id": None}]


def test_issuing_returns_the_cogs_the_profitability_report_needs(stock):
    result = stock.issue_stock("key-1", location_id=4, lines=_lines())
    assert result["sale_number"].startswith("SALE-")
    assert result["cost_total"] == D("20.00")        # 2 × 10.00
    assert result["lines"][0]["unit_cost"] == D("10")


def test_issuing_twice_with_the_same_key_does_not_issue_twice(stock):
    """The contract the whole separate-database design rests on.

    A timeout tells the caller nothing about whether the stock moved, so it retries
    with the same key. If that issued again, every timeout would double-deduct stock.
    """
    first = stock.issue_stock("same-key", location_id=4, lines=_lines())
    second = stock.issue_stock("same-key", location_id=4, lines=_lines())

    assert first["sale_number"] == second["sale_number"]
    assert len([c for c in stock.calls if c[0] == "issue"]) == 1


def test_a_different_key_issues_again(stock):
    stock.issue_stock("k1", location_id=4, lines=_lines())
    stock.issue_stock("k2", location_id=4, lines=_lines())
    assert len(stock.issued) == 2


def test_returns_are_idempotent_too(stock):
    first = stock.return_stock("ret-1", location_id=4, lines=_lines())
    second = stock.return_stock("ret-1", location_id=4, lines=_lines())
    assert first["replayed"] is False
    assert second["replayed"] is True
    assert len([c for c in stock.calls if c[0] == "return"]) == 1


# ---------------------------------------------------------------------------
# The two failure modes, which callers MUST treat differently
# ---------------------------------------------------------------------------
def test_a_refusal_is_a_stock_error(stock):
    """The stock system understood and said no — retrying unchanged fails again."""
    stock.fail_with = StockError("That period is closed.")
    with pytest.raises(StockError):
        stock.issue_stock("k", location_id=4, lines=_lines())


def test_unreachable_is_a_different_exception(stock):
    """We do NOT know whether the stock moved. The invoice stays PENDING_STOCK and is
    retried with the same key — which is exactly why the retry has to be safe."""
    stock.fail_with = StockUnavailable("connection reset")
    with pytest.raises(StockUnavailable):
        stock.issue_stock("k", location_id=4, lines=_lines())

    # …and the retry, once the link is back, still works and issues exactly once.
    result = stock.issue_stock("k", location_id=4, lines=_lines())
    assert result["sale_number"]
    assert len(stock.issued) == 1


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def test_get_gateway_honours_the_setting(settings):
    settings.STOCK_GATEWAY = "stocklink.fake.FakeStockGateway"
    assert isinstance(get_gateway(), FakeStockGateway)


def test_the_http_gateway_reports_an_unreachable_server_as_unavailable(settings):
    """Not as "the stock did not move" — the distinction the whole retry rests on."""
    from stocklink.http import HttpStockGateway

    gateway = HttpStockGateway(base_url="http://127.0.0.1:9/api/v1/", token="x")
    with pytest.raises(StockUnavailable):
        gateway.whoami()


# ---------------------------------------------------------------------------
# Integration — proves the fake still matches the real API
# ---------------------------------------------------------------------------
integration = pytest.mark.skipif(
    not os.environ.get("STOCK_API_TOKEN"),
    reason="set STOCK_API_TOKEN (and run Stock AI) to check the live contract")


@pytest.mark.integration
@integration
def test_live_whoami_and_catalog_match_the_contract():
    from stocklink.http import HttpStockGateway

    gateway = HttpStockGateway()
    who = gateway.whoami()
    assert who["team_id"]

    rows = gateway.products(sellable=True, page_size=5)
    assert rows, "no sellable products came back"
    row = rows[0]
    for field in ("id", "sku", "name", "unit_label", "tax_key", "unit_price", "packs"):
        assert field in row, f"the live API stopped returning '{field}'"
    assert isinstance(row["unit_price"], Decimal)

    quoted = gateway.quote(row["id"])
    assert isinstance(quoted["price"], Decimal)
