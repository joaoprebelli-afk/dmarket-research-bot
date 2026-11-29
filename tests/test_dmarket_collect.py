import json
import sqlite3

import httpx

from dmr.collect import collect
from dmr.dmarket import parse_offers, parse_sales, parse_targets

TITLE = "AK-47 | Redline (Field-Tested)"

# Shapes follow the 200-response examples in DMarket's Trading API spec.
OFFERS = {"items": [
    {"offerId": "o1", "priceCents": "1599", "offerType": "dmarket", "createdAt": "2026-06-17T10:30:00Z",
     "attributes": {"title": TITLE, "tradeLockDays": 0,
                    "cs2": {"float": "0.2356", "floatPart": "FLOAT_PART_FT_2", "paintSeed": 412, "phase": "",
                            "stickers": [{"id": 1}]}}},
    {"offerId": "o2", "priceCents": "1700", "offerType": "dmarket",
     "attributes": {"title": "AK-47 | Redline (Field-Tested) Extra", "cs2": {}}},
    {"offerId": "p1", "priceCents": "1200", "offerType": "p2p", "attributes": {"title": TITLE, "cs2": {}}},
], "total": "3", "cursor": ""}
TARGETS = {"orders": [
    {"amount": "3", "price": "1400", "title": TITLE, "attributes": {"floatPartValue": "any"}},
    {"amount": "1", "price": "1500", "title": TITLE, "attributes": {"floatPartValue": "FT-0"}},
]}
SALES = {"sales": [
    {"price": "15.20", "date": "1784219849", "txOperationType": "Offer",
     "offerAttributes": {"floatValue": 0.31, "paintSeed": 5}},
    {"price": "14.10", "date": "1784133449", "txOperationType": "Target", "offerAttributes": {}},
]}
FEES = {"defaultFee": {"fraction": "0.05", "minAmount": 1},
        "reducedFees": [{"title": TITLE, "fraction": "0.02", "minPrice": 100, "maxPrice": 5000,
                         "expiresAt": 1893456000}]}
AGG = {"aggregatedPrices": [{"title": TITLE, "orderBestPrice": {"Currency": "USD", "Amount": "1500"},
                             "orderCount": "4", "offerBestPrice": {"Currency": "USD", "Amount": "1599"},
                             "offerCount": "2"}], "nextCursor": ""}


def test_parsers():
    offers, inexact, non_dm = parse_offers(OFFERS, TITLE)
    assert [o.price_cents for o in offers] == [1599] and inexact == 1 and non_dm == 1
    assert offers[0].stickers == 1 and offers[0].float_part == "FT-2"
    bids = parse_targets(TARGETS, TITLE)
    assert [b.price_cents for b in bids] == [1400, 1500] and bids[0].amount == 3
    sales = parse_sales(SALES, TITLE)
    assert [s.price_cents for s in sales] == [1520, 1410]
    assert sales[0].sold_at.startswith("2026-")
    assert len({s.dedup_key for s in sales}) == 2


def handler(request: httpx.Request):
    p = request.url.path
    if request.method == "POST" and p == "/marketplace-api/v1/aggregated-prices":
        return httpx.Response(200, json=AGG)
    if p == "/exchange/v1/customized-fees":
        return httpx.Response(200, json=FEES)
    if p == "/marketplace-api/v2/offers":
        return httpx.Response(200, json=OFFERS)
    if p.startswith("/marketplace-api/v1/targets-by-title/"):
        return httpx.Response(200, json=TARGETS)
    if p == "/trade-aggregator/v1/last-sales":
        return httpx.Response(200, json=SALES)
    return httpx.Response(404)


def test_collect_end_to_end_mocked(tmp_path):
    dbp = tmp_path / "t.sqlite3"
    s = collect([TITLE], 20, dbp, transport=httpx.MockTransport(handler))
    assert s["status"] == "ok" and s["calls"] == 4 and s["errors"] == 0  # last-sales excluded by default
    t = s["titles"][TITLE]
    assert t["best_ask"] == "$15.99" and t["best_bid"] == "$15.00" and t["best_bid_any_attrs"] == "$14.00"
    # cheapest offer is FT-2, so the FT-0-only order (1500) must NOT match it
    assert t["best_bid_matching_best_ask"] == "$14.00"
    assert t["agg_best_offer"] == "$15.99" and t["agg_best_order"] == "$15.00"
    assert s["fees"] == {"default_fraction": "0.05", "default_min_cents": 1, "reduced": 1,
                         "reduced_skipped_invalid": 0}
    assert "sales" not in t
    collect([TITLE], 20, dbp, transport=httpx.MockTransport(handler))
    con = sqlite3.connect(dbp)
    assert con.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM offers").fetchone()[0] == 2  # one per run
    assert con.execute("SELECT COUNT(*) FROM aggregated_prices").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM fee_schedules").fetchone()[0] == 4  # default + reduced, per run
    assert con.execute("SELECT COUNT(*) FROM api_log").fetchone()[0] == 8
    assert not con.execute("SELECT 1 FROM api_log WHERE path LIKE '%last-sales%'").fetchone()
    raw = con.execute("SELECT params_json FROM raw_responses WHERE endpoint LIKE '%aggregated%'").fetchone()[0]
    assert json.loads(raw)["includeP2p"] is False


def test_last_sales_only_when_explicitly_requested(tmp_path):
    dbp = tmp_path / "ls.sqlite3"
    s = collect([TITLE], 20, dbp, endpoints={"last_sales"}, transport=httpx.MockTransport(handler))
    assert s["titles"][TITLE]["new_sales"] == 2
    s2 = collect([TITLE], 20, dbp, endpoints={"last_sales"}, transport=httpx.MockTransport(handler))
    assert s2["titles"][TITLE]["new_sales"] == 0  # dedup


def test_collect_stops_on_unauthorized(tmp_path):
    s = collect([TITLE, "Revolution Case"], 20, tmp_path / "u.sqlite3",
                transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"Code": "Unauthorized"})))
    assert s["status"] == "unauthorized" and s["calls"] == 1
