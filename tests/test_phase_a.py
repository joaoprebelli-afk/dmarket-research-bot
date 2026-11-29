"""Phase A: DMarket-only offers, controlled aggregated-prices POST, fee parsing, exact attribute matching.

No network: every test uses httpx.MockTransport or pure functions. Keys are throwaway, generated here.
"""
import json
import sqlite3

import httpx
import pytest
from nacl.signing import SigningKey

from dmr import db
from dmr.collect import collect
from dmr.dmarket import Bid, DMarketClient, Offer, aggregated_body, parse_aggregated, parse_offers
from dmr.fees import FeeParseError, parse_fees
from dmr.gateway import (BlockedRequest, DMarketSigner, Gateway, check_allowed,
                         validate_aggregated_prices_body)
from dmr.matching import best_bid_for, bid_matches_offer, is_unrestricted, normalize_float_part

AGG_PATH = "/marketplace-api/v1/aggregated-prices"
TITLE = "AK-47 | Redline (Field-Tested)"


class Spy:
    def __init__(self, handler=lambda r: httpx.Response(200, json={})):
        self.handler, self.requests = handler, []

    def __call__(self, request):
        self.requests.append(request)
        return self.handler(request)


def gw(spy, **kw):
    return Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None, **kw)


def raw(body) -> bytes:
    return json.dumps(body).encode()


def good_body(**over):
    b = aggregated_body([TITLE])
    b.update(over)
    return b


# ---- 1. P2P never reaches the database --------------------------------------------------

def test_offers_request_uses_offertype_dmarket():
    spy = Spy(lambda r: httpx.Response(200, json={"items": []}))
    with gw(spy) as g:
        DMarketClient(g).offers(TITLE, 5)
    (req,) = spy.requests
    assert req.url.params["offerType"] == "dmarket"


@pytest.mark.parametrize("offer_type", ["p2p", "all", None, "", "DMARKET"])
def test_non_dmarket_offers_dropped_by_parser(offer_type):
    item = {"offerId": "x", "priceCents": "100", "attributes": {"title": TITLE, "cs2": {}}}
    if offer_type is not None:
        item["offerType"] = offer_type
    offers, _, non_dm = parse_offers({"items": [item]}, TITLE)
    assert offers == [] and non_dm == 1


def test_p2p_offers_never_stored(tmp_path):
    payload = {"items": [
        {"offerId": "d1", "priceCents": "900", "offerType": "dmarket", "attributes": {"title": TITLE, "cs2": {}}},
        {"offerId": "p1", "priceCents": "500", "offerType": "p2p", "attributes": {"title": TITLE, "cs2": {}}},
    ]}
    dbp = tmp_path / "p.sqlite3"
    s = collect([TITLE], 5, dbp, endpoints={"offers"},
                transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    assert s["titles"][TITLE]["offers_dropped_non_dmarket"] == 1
    con = sqlite3.connect(dbp)
    assert con.execute("SELECT offer_id, offer_type FROM offers").fetchall() == [("d1", "dmarket")]


def test_db_refuses_p2p_offer_rows(tmp_path):
    con = db.connect(tmp_path / "r.sqlite3")
    run = db.start_run(con, signed=False)
    p2p = Offer("p1", TITLE, "p2p", 500, None, None, None, "", 0, None, None)
    with pytest.raises(ValueError):
        db.insert_offers(con, run, db.item_id(con, TITLE), [p2p], db.now())
    with pytest.raises(sqlite3.IntegrityError):  # schema CHECK as a second layer
        con.execute("INSERT INTO offers(run_id,item_id,offer_id,offer_type,price_cents,observed_at) "
                    "VALUES (?,?,?,?,?,?)", (run, 1, "p2", "p2p", 500, db.now()))


def test_migration_adds_columns_to_old_db(tmp_path):
    p = tmp_path / "old.sqlite3"
    old = sqlite3.connect(p)
    old.execute("CREATE TABLE offers (run_id INTEGER, item_id INTEGER, offer_id TEXT, offer_type TEXT, "
                "price_cents INTEGER, float_value TEXT, paint_seed INTEGER, phase TEXT, stickers INTEGER, "
                "trade_lock_days INTEGER, created_at TEXT, observed_at TEXT)")
    old.commit()
    old.close()
    con = db.connect(p)
    assert "float_part" in {r[1] for r in con.execute("PRAGMA table_info(offers)")}


# ---- 2. Aggregated prices: the only POST, strictly validated -----------------------------

def test_aggregated_body_has_include_p2p_false():
    b = aggregated_body([TITLE])
    assert b["filter"]["includeP2p"] is False and b["filter"]["game"] == "a8db"
    validate_aggregated_prices_body(raw(b))


def test_aggregated_post_sent_with_include_p2p_false_and_signed():
    sk = SigningKey.generate()
    pub = sk.verify_key.encode().hex()
    spy = Spy(lambda r: httpx.Response(200, json={"aggregatedPrices": []}))
    with gw(spy, signer=DMarketSigner(pub, bytes(sk).hex())) as g:
        DMarketClient(g).aggregated_prices(["StatTrak™ AK-47 | Redline (Field-Tested)", TITLE])
    (req,) = spy.requests
    assert req.method == "POST" and req.url.path == AGG_PATH and not req.url.query
    body = json.loads(req.content)
    assert body["filter"]["includeP2p"] is False
    assert req.headers["Content-Type"] == "application/json"
    # signature covers method + path + exact body bytes + timestamp
    msg = b"POST" + AGG_PATH.encode() + req.content + req.headers["X-Sign-Date"].encode()
    sk.verify_key.verify(msg, bytes.fromhex(req.headers["X-Request-Sign"].removeprefix("dmar ed25519 ")))


def test_aggregated_post_allowed_through_hook():
    spy = Spy()
    with gw(spy) as g:
        g._client.post(AGG_PATH, content=raw(good_body()))
    assert len(spy.requests) == 1


BAD_BODIES = {
    "include_p2p_true": good_body(filter={"game": "a8db", "titles": [TITLE], "includeP2p": True}),
    "include_p2p_missing": good_body(filter={"game": "a8db", "titles": [TITLE]}),
    "include_p2p_string": good_body(filter={"game": "a8db", "titles": [TITLE], "includeP2p": "false"}),
    "include_p2p_zero": good_body(filter={"game": "a8db", "titles": [TITLE], "includeP2p": 0}),
    "other_game": good_body(filter={"game": "9a92", "titles": [TITLE], "includeP2p": False}),
    "extra_filter_field": good_body(filter={"game": "a8db", "titles": [TITLE], "includeP2p": False, "x": 1}),
    "extra_top_field": good_body(offerId="abc"),
    "buy_payload": {"offers": [{"offerId": "o", "price": {"amount": "1", "currency": "USD"}, "type": "dmarket"}]},
    "no_titles": good_body(filter={"game": "a8db", "titles": [], "includeP2p": False}),
    "101_titles": good_body(filter={"game": "a8db", "titles": [f"t{i}" for i in range(101)], "includeP2p": False}),
    "dup_titles": good_body(filter={"game": "a8db", "titles": [TITLE, TITLE], "includeP2p": False}),
    "non_str_title": good_body(filter={"game": "a8db", "titles": [123], "includeP2p": False}),
    "control_char_title": good_body(filter={"game": "a8db", "titles": ["a\nb"], "includeP2p": False}),
    "limit_int": good_body(limit=100),
    "limit_zero": good_body(limit="0"),
    "limit_too_big": good_body(limit="101"),
    "cursor_not_str": good_body(cursor=5),
    "missing_limit": {"filter": {"game": "a8db", "titles": [TITLE], "includeP2p": False}},
    "array_body": [1, 2],
}


@pytest.mark.parametrize("name", sorted(BAD_BODIES))
def test_invalid_aggregated_bodies_rejected(name):
    spy = Spy()
    with gw(spy) as g:
        with pytest.raises(BlockedRequest):
            g.read_post(AGG_PATH, BAD_BODIES[name])
        with pytest.raises(BlockedRequest):  # also when bypassing read_post
            g._client.post(AGG_PATH, content=raw(BAD_BODIES[name]))
    assert spy.requests == []


@pytest.mark.parametrize("content", [b"", b"not json", b'{"filter":{"game":"a8db","game":"a8db",'
                                                         b'"titles":["x"],"includeP2p":false},"limit":"1"}',
                                     b"\xff\xfe", b"{" + b" " * 70000 + b"}"])
def test_malformed_raw_bodies_rejected(content):
    with pytest.raises(BlockedRequest):
        check_allowed("POST", AGG_PATH, body=content)


def test_aggregated_post_with_query_string_blocked():
    spy = Spy()
    with gw(spy) as g, pytest.raises(BlockedRequest):
        g._client.post(AGG_PATH + "?x=1", content=raw(good_body()))
    assert spy.requests == []


def test_aggregated_endpoint_rejects_get_and_get_rejects_body():
    spy = Spy()
    with gw(spy) as g:
        with pytest.raises(BlockedRequest):
            g.get(AGG_PATH)
        with pytest.raises(BlockedRequest):
            g._client.request("GET", "/marketplace-api/v2/offers", content=b'{"a":1}')
    assert spy.requests == []


@pytest.mark.parametrize("path", [
    "/marketplace-api/v2/offers",
    "/marketplace-api/v1/aggregated-prices/",
    "/marketplace-api/v1/aggregated-pricesX",
    "/marketplace-api/v2/aggregated-prices",
    "/marketplace-api/v1/user-targets/create",
    "/marketplace-api/v2/offers:batchCreate",
    "/marketplace-api/v1/deposit-assets",
    "/exchange/v1/withdraw-assets",
])
def test_other_post_endpoints_blocked_even_with_valid_body(path):
    spy = Spy()
    with gw(spy) as g:
        with pytest.raises(BlockedRequest):
            g.read_post(path, good_body())
        with pytest.raises(BlockedRequest):
            g._client.post(path, content=raw(good_body()))
    assert spy.requests == []


def test_streaming_body_blocked():
    spy = Spy()

    def gen():
        yield raw(good_body())
    with gw(spy) as g, pytest.raises(BlockedRequest):
        g._client.post(AGG_PATH, content=gen())
    assert spy.requests == []


def test_narrowed_gateway_blocks_aggregated_post():
    spy = Spy()
    with gw(spy, endpoints={"offers", "targets", "last_sales"}) as g:
        with pytest.raises(BlockedRequest):
            g.read_post(AGG_PATH, good_body())
    assert spy.requests == []


def test_parse_aggregated_exact_titles_and_money():
    payload = {"aggregatedPrices": [
        {"title": TITLE, "orderBestPrice": {"Currency": "USD", "Amount": "1500"}, "orderCount": "4",
         "offerBestPrice": {"Currency": "USD", "Amount": "1599"}, "offerCount": "2"},
        {"title": TITLE + " Extra", "orderBestPrice": {"Currency": "USD", "Amount": "1"}, "orderCount": "1",
         "offerBestPrice": {"Currency": "USD", "Amount": "1"}, "offerCount": "1"},
        {"title": "Revolution Case", "orderBestPrice": {"Currency": "USD", "Amount": "0"}, "orderCount": "0",
         "offerBestPrice": None, "offerCount": "0"},
    ]}
    rows = parse_aggregated(payload, [TITLE, "Revolution Case"])
    assert [(r.title, r.offer_best_cents, r.order_best_cents) for r in rows] == [
        (TITLE, 1599, 1500), ("Revolution Case", None, None)]
    with pytest.raises(ValueError):
        parse_aggregated({"aggregatedPrices": [{"title": TITLE, "offerBestPrice": {"Currency": "EUR", "Amount": "1"}}]},
                         [TITLE])


def test_collect_chunks_aggregated_at_100_titles(tmp_path):
    titles = [f"Item {i}" for i in range(150)]
    spy = Spy(lambda r: httpx.Response(200, json={"aggregatedPrices": []}))
    collect(titles, 5, tmp_path / "c.sqlite3", endpoints={"aggregated_prices"}, transport=httpx.MockTransport(spy))
    sizes = [len(json.loads(r.content)["filter"]["titles"]) for r in spy.requests]
    assert sizes == [100, 50]


# ---- 3. Fees: default and reduced ----------------------------------------------------------

FEE_PAYLOAD = {
    "defaultFee": {"fraction": "0.05", "minAmount": 2},
    "reducedFees": [
        {"title": TITLE, "fraction": "0.02", "minPrice": 100, "maxPrice": 5000, "expiresAt": 2_000_000_000},
        {"title": TITLE, "fraction": "0.03", "minPrice": 1000, "maxPrice": 2000, "expiresAt": 2_000_000_000},
        {"title": "Old Item", "fraction": "0.01", "minPrice": 0, "maxPrice": 99999, "expiresAt": 1_000_000_000},
        {"title": "Ms Item", "fraction": "0.01", "minPrice": 0, "maxPrice": 99999, "expiresAt": 2_000_000_000_000},
        {"title": "Bad", "fraction": "1.5", "minPrice": 0, "maxPrice": 1, "expiresAt": 2_000_000_000},
        {"title": "Bad2", "fraction": "0.01", "minPrice": 10, "maxPrice": 1, "expiresAt": 2_000_000_000},
        {"title": "Bad3", "fraction": "0.01", "minPrice": 0, "maxPrice": 1},
    ],
}
NOW = 1_800_000_000


def test_default_fee_parsed():
    book, skipped = parse_fees(FEE_PAYLOAD)
    assert book.default.fraction == "0.05" and book.default.min_amount_cents == 2 and book.default.verified
    assert skipped == 3 and len(book.reduced) == 4
    f = book.schedule_for("Unknown", 1000, NOW)
    assert f is book.default and f.seller_fee(1000) == 50 and f.seller_fee(10) == 2


def test_reduced_fee_applies_within_price_band_and_validity():
    book, _ = parse_fees(FEE_PAYLOAD)
    assert book.schedule_for(TITLE, 500, NOW).fraction == "0.02"
    assert book.schedule_for(TITLE, 1500, NOW).fraction == "0.03"   # overlap: highest (conservative)
    assert book.schedule_for(TITLE, 6000, NOW).fraction == "0.05"   # outside band -> default
    assert book.schedule_for(TITLE, 99, NOW).fraction == "0.05"
    assert book.schedule_for("Old Item", 500, NOW).fraction == "0.05"  # expired -> default
    assert book.schedule_for("Ms Item", 500, NOW).fraction == "0.01"   # ms timestamp normalised
    assert book.schedule_for(TITLE, 500, NOW).min_amount_cents == 2      # default minimum still applies


@pytest.mark.parametrize("payload", [
    {}, {"defaultFee": {"fraction": "0.05", "minAmount": 1}},
    {"defaultFee": {"fraction": "abc", "minAmount": 1}, "reducedFees": []},
    {"defaultFee": {"fraction": "-0.1", "minAmount": 1}, "reducedFees": []},
    {"defaultFee": {"fraction": 0.05, "minAmount": 1}, "reducedFees": []},
    {"defaultFee": {"fraction": "0.05", "minAmount": -1}, "reducedFees": []},
    {"defaultFee": {"fraction": "0.05", "minAmount": True}, "reducedFees": []},
])
def test_invalid_default_fee_rejected(payload):
    with pytest.raises(FeeParseError):
        parse_fees(payload)


def test_fees_persisted_with_expiry_and_request_is_dmarket(tmp_path):
    spy = Spy(lambda r: httpx.Response(200, json=FEE_PAYLOAD))
    dbp = tmp_path / "f.sqlite3"
    s = collect([TITLE], 5, dbp, endpoints={"fees"}, transport=httpx.MockTransport(spy))
    assert s["fees"]["reduced"] == 4 and s["fees"]["reduced_skipped_invalid"] == 3
    assert spy.requests[0].url.params["offerType"] == "dmarket"
    con = sqlite3.connect(dbp)
    rows = con.execute("SELECT i.title, f.fraction, f.min_price_cents, f.max_price_cents, f.expires_at "
                       "FROM fee_schedules f LEFT JOIN items i ON i.id=f.item_id ORDER BY f.rowid").fetchall()
    assert rows[0] == (None, "0.05", None, None, None)
    assert rows[1] == (TITLE, "0.02", 100, 5000, "2033-05-18T03:33:20+00:00")


def test_fee_pagination_stops_on_short_page(tmp_path):
    full = {"defaultFee": {"fraction": "0.05", "minAmount": 1},
            "reducedFees": [{"title": f"T{i}", "fraction": "0.02", "minPrice": 0, "maxPrice": 10,
                             "expiresAt": 2_000_000_000} for i in range(100)]}
    short = {"defaultFee": full["defaultFee"], "reducedFees": full["reducedFees"][:3]}
    spy = Spy(lambda r: httpx.Response(200, json=full if r.url.params["offset"] == "0" else short))
    s = collect([TITLE], 5, tmp_path / "g.sqlite3", endpoints={"fees"}, transport=httpx.MockTransport(spy))
    assert len(spy.requests) == 2 and s["fees"]["reduced"] == 103


# ---- 4. Exact attribute matching -----------------------------------------------------------

def offer(float_part="FLOAT_PART_FT_2", phase="", seed=412):
    return Offer("o", TITLE, "dmarket", 1000, "0.25", normalize_float_part(float_part), seed, phase, 0, None, None)


def test_float_part_normalisation():
    assert normalize_float_part("FLOAT_PART_FT_2") == "FT-2"
    assert normalize_float_part("FLOAT_PART_FN_6") == "FN-6"
    assert normalize_float_part("FLOAT_PART_UNSPECIFIED") is None
    assert normalize_float_part(None) is None


@pytest.mark.parametrize("attrs,expected", [
    ({}, True),
    ({"floatPartValue": "any", "phase": "any", "paintSeed": "any"}, True),
    ({"floatPartValue": "FT-2"}, True),
    ({"floatPartValue": "FT-0"}, False),
    ({"floatPartValue": "ft-2"}, False),          # exact, case-sensitive
    ({"paintSeed": "412"}, True),
    ({"paintSeed": 412}, True),
    ({"paintSeed": "413"}, False),
    ({"phase": "phase-2"}, False),                # non-Doppler offer cannot satisfy a phase order
    ({"floatPartValue": "FT-2", "paintSeed": "1"}, False),
    ({"exterior": "field-tested"}, False),        # unknown constraint -> cannot prove a fill
])
def test_bid_matching_non_doppler(attrs, expected):
    assert bid_matches_offer(attrs, offer()) is expected


@pytest.mark.parametrize("attrs,expected", [
    ({"phase": "phase-2"}, True),
    ({"phase": "phase-1"}, False),
    ({"phase": "Phase-2"}, False),
    ({"phase": "phase-2", "floatPartValue": "FN-0"}, False),  # offer float bucket unknown
])
def test_bid_matching_doppler(attrs, expected):
    o = offer(float_part="FLOAT_PART_UNSPECIFIED", phase="phase-2", seed=None)
    assert bid_matches_offer(attrs, o) is expected


def test_best_bid_picks_highest_matching_with_amount():
    bids = [Bid(TITLE, 1500, 1, {"floatPartValue": "FT-0"}),
            Bid(TITLE, 1450, 0, {"floatPartValue": "any"}),
            Bid(TITLE, 1400, 2, {"floatPartValue": "FT-2"}),
            Bid(TITLE, 1300, 5, {"floatPartValue": "any"}),
            Bid("Other", 9999, 5, {})]
    assert best_bid_for(offer(), bids).price_cents == 1400
    assert best_bid_for(offer(float_part="FLOAT_PART_FT_4"), bids).price_cents == 1300
    assert is_unrestricted({"floatPartValue": "any"}) and not is_unrestricted({"floatPartValue": "FT-0"})


# ---- 5. Credentials never logged, including the POST path ---------------------------------

def test_no_credentials_in_db_or_output_with_post(tmp_path, capsys):
    from tests.test_dmarket_collect import handler

    sk = SigningKey.generate()
    pub, sec = sk.verify_key.encode().hex(), bytes(sk).hex()
    dbp = tmp_path / "s.sqlite3"
    s = collect([TITLE], 5, dbp, signer=DMarketSigner(pub, sec), transport=httpx.MockTransport(handler))
    print(json.dumps(s))
    out = capsys.readouterr().out
    dump = "\n".join(sqlite3.connect(dbp).iterdump())
    blob = dbp.read_bytes()
    assert s["status"] == "ok"
    for secret in (pub, sec):
        assert secret not in out and secret not in dump and secret.encode() not in blob
    assert "dmar ed25519" not in dump and "X-Request-Sign" not in dump
