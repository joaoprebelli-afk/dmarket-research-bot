"""ACCOUNT_READ profile and account-once (mocked transport, throwaway keys, no network)."""
import json
import sqlite3

import httpx
import pytest
from nacl.signing import SigningKey

from dmr import config, db, portfolio
from dmr.account import parse_balance, parse_closed_offers, parse_inventory, parse_user_offers
from dmr.collect import collect_account, run_account_once
from dmr.gateway import BlockedRequest, DMarketSigner, Gateway

AK = "AK-47 | Redline (Field-Tested)"


def item(asset_id, title, **top):
    return {"attributes": {"id": asset_id, "title": title, "steamAssetId": "4000", "tradable": True,
                           "saleRestricted": False, "unlockDate": None}, "inMarket": True, **top}


INV_PAGES = {
    "": {"items": [item("a1", AK), item("a2", "Revolution Case")], "total": "3", "cursor": "c2"},
    "c2": {"items": [item("a3", "USP-S | Cortex (Field-Tested)")], "total": "3", "cursor": ""},
}
USER_OFFERS = {"items": [item("a9", "AWP | Atheris (Field-Tested)", offerId="o9", priceCents="450",
                              offerType="dmarket")], "total": "1", "cursor": ""}
BALANCE = {"usd": "2500", "usdAvailableToWithdraw": "2000", "dmc": "0", "dmcAvailableToWithdraw": "0"}
CLOSED = {"Trades": [{"OfferID": "oc1", "AssetID": "old1", "Title": AK, "Price": {"Currency": "USD", "Amount": 4.5},
                      "Fee": {"Amount": {"Currency": "USD", "Amount": 0.23}, "Percent": "5"},
                      "Status": "successful", "OfferClosedAt": "1784219849"}], "Cursor": ""}


def handler(request):
    p = request.url.path
    if p == "/account/v1/balance":
        return httpx.Response(200, json=BALANCE)
    if p == "/marketplace-api/v2/user/inventory":
        return httpx.Response(200, json=INV_PAGES[request.url.params.get("cursor", "")])
    if p == "/marketplace-api/v2/user/offers":
        return httpx.Response(200, json=USER_OFFERS)
    if p == "/marketplace-api/v1/user-offers/closed":
        return httpx.Response(200, json=CLOSED)
    return httpx.Response(404)


class Spy:
    def __init__(self, h):
        self.h, self.requests = h, []

    def __call__(self, r):
        self.requests.append(r)
        return self.h(r)


def keys():
    sk = SigningKey.generate()
    return sk.verify_key.encode().hex(), bytes(sk).hex()


def signer():
    return DMarketSigner(*keys())


# ---- profiles ------------------------------------------------------------------------------

ACCOUNT_PATHS = ["/marketplace-api/v2/user/inventory", "/marketplace-api/v2/user/offers", "/account/v1/balance",
                 "/marketplace-api/v1/user-offers/closed"]


@pytest.mark.parametrize("path", ACCOUNT_PATHS)
def test_default_gateway_blocks_account_endpoints(path):
    spy = Spy(handler)
    with Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None) as g:
        with pytest.raises(BlockedRequest):
            g.get(path)
        with pytest.raises(BlockedRequest):
            g._client.get(path)
    assert spy.requests == []


@pytest.mark.parametrize("path", ACCOUNT_PATHS)
def test_account_profile_allows_the_four_reads(path):
    spy = Spy(handler)
    with Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None,
                 endpoints=config.ACCOUNT_READ_ENDPOINTS) as g:
        g.get(path)
    assert len(spy.requests) == 1 and spy.requests[0].method == "GET"


@pytest.mark.parametrize("path", ["/marketplace-api/v2/offers", "/account/v1/user", "/marketplace-api/v2/user/targets",
                                  "/marketplace-api/v1/user-targets/closed", "/marketplace-api/v2/p2p/deals"])
def test_account_profile_blocks_everything_else(path):
    spy = Spy(handler)
    with Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None,
                 endpoints=config.ACCOUNT_READ_ENDPOINTS) as g, pytest.raises(BlockedRequest):
        g.get(path)
    assert spy.requests == []


def test_account_profile_blocks_all_posts():
    spy = Spy(handler)
    with Gateway(transport=httpx.MockTransport(spy), sleep=lambda s: None,
                 endpoints=config.ACCOUNT_READ_ENDPOINTS) as g:
        for path in ("/marketplace-api/v1/aggregated-prices", "/marketplace-api/v2/offers:batchCreate",
                     "/marketplace-api/v2/offers:batchUpdate", "/marketplace-api/v2/offers:batchDelete"):
            with pytest.raises(BlockedRequest):
                g._client.post(path, content=b"{}")
        with pytest.raises(BlockedRequest):
            g._client.patch("/exchange/v1/offers-buy", content=b"{}")
    assert spy.requests == []


def test_profiles_cannot_be_mixed():
    with pytest.raises(ValueError, match="mixed"):
        Gateway(endpoints={"offers", "inventory"})


def test_profiles_cover_allowlist_exactly():
    from dmr.gateway import ALLOWLIST
    assert config.MARKET_ENDPOINTS | config.ACCOUNT_READ_ENDPOINTS == ALLOWLIST.keys()
    assert all(ALLOWLIST[n][0] == "GET" for n in config.ACCOUNT_READ_ENDPOINTS)


# ---- parsers -------------------------------------------------------------------------------

def test_parsers():
    inv, cur = parse_inventory(INV_PAGES[""])
    assert [i.asset_id for i in inv] == ["a1", "a2"] and cur == "c2" and inv[0].in_market is True
    offers, _ = parse_user_offers(USER_OFFERS)
    assert offers[0].asset_id == "a9" and offers[0].price_cents == 450
    bal = parse_balance(BALANCE)
    assert bal.usd_cents == 2500 and bal.usd_withdrawable_cents == 2000
    (c,), _ = parse_closed_offers(CLOSED)
    assert c.price_cents == 450 and c.fee_cents == 23 and c.closed_at.startswith("2026-")
    with pytest.raises(ValueError):
        parse_balance({"usd": "12.50", "usdAvailableToWithdraw": "0"})
    with pytest.raises(ValueError):
        parse_inventory({"items": [{"attributes": {"title": AK}}]})


# ---- account-once end to end ----------------------------------------------------------------

def test_first_account_read_creates_personal_baseline(tmp_path):
    dbp = tmp_path / "a.sqlite3"
    spy = Spy(handler)
    s = collect_account(dbp, signer=signer(), transport=httpx.MockTransport(spy))
    assert s["status"] == "ok" and s["baseline"] == "created"
    assert s["calls"] == 5 == len(spy.requests)          # balance + 2 inventory pages + listings + closed
    assert all(r.method == "GET" for r in spy.requests)
    assert s["assets"] == {"PERSONAL": 4, "BOT_OWNED": 0, "MANUALLY_AUTHORIZED": 0}  # a1, a2, a3 + listed a9
    assert s["balance"] == {"marketplace_usable": "$25.00", "withdrawable": "$20.00"}
    cap = s["capital"]
    assert cap["marketplace_usable_cents"] == 2500 and cap["withdrawable_cents"] == 2000
    assert cap["bot"]["cash_cents"] == 969 and cap["personal"]["cash_cents"] == 1531  # 2500 - 969, not - 2000
    assert cap["usable_not_withdrawable_cents"] == 500 and cap["usable_not_withdrawable_origin"] == "unverified"
    con = db.connect(dbp)
    for asset in ("a1", "a2", "a3", "a9"):
        assert not portfolio.can_trade(con, asset, portfolio.get_asset(con, asset)["title"], "sell", 10**6).allowed
    assert con.execute("SELECT fee_cents FROM account_closed_offers").fetchone()[0] == 23


def test_second_read_registers_new_assets_as_personal(tmp_path):
    dbp = tmp_path / "b.sqlite3"
    collect_account(dbp, signer=signer(), transport=httpx.MockTransport(handler))
    INV_PAGES["c2"]["items"].append(item("gift", "Glock-18 | Water Elemental (Field-Tested)"))
    try:
        s = collect_account(dbp, signer=signer(), transport=httpx.MockTransport(handler))
    finally:
        INV_PAGES["c2"]["items"].pop()
    assert s["baseline"] == "exists" and s["registered"]["new_personal"] == 1
    con = db.connect(dbp)
    assert portfolio.get_asset(con, "gift")["classification"] == "PERSONAL"
    assert con.execute("SELECT items FROM baseline").fetchone()[0] == 4  # baseline unchanged


def test_incomplete_read_protects_but_does_not_freeze_baseline(tmp_path):
    def flaky(r):
        if r.url.path == "/marketplace-api/v2/user/inventory" and r.url.params.get("cursor") == "c2":
            return httpx.Response(500)
        return handler(r)
    dbp = tmp_path / "c.sqlite3"
    s = collect_account(dbp, signer=signer(), transport=httpx.MockTransport(flaky))
    assert s["status"] == "partial" and s["baseline"] == "pending (read incomplete)"
    con = db.connect(dbp)
    assert not portfolio.has_baseline(con)
    assert portfolio.get_asset(con, "a1")["classification"] == "PERSONAL"


def test_account_once_hard_limits(tmp_path):
    endless = {"items": [item("x", AK)], "cursor": "more"}

    def h(r):
        return httpx.Response(200, json=endless if "user/" in r.url.path else
                              (BALANCE if "balance" in r.url.path else {"Trades": [], "Cursor": "more"}))
    spy = Spy(h)
    s = collect_account(tmp_path / "d.sqlite3", signer=signer(), transport=httpx.MockTransport(spy))
    assert len(spy.requests) <= config.ACCOUNT_MAX_CALLS == 20
    assert s["inventory_complete"] is False and s["baseline"] == "pending (read incomplete)"


def test_account_once_stops_on_401_and_no_retries(tmp_path):
    spy = Spy(lambda r: httpx.Response(401, json={"Code": "Unauthorized"}))
    s = collect_account(tmp_path / "e.sqlite3", signer=signer(), transport=httpx.MockTransport(spy))
    assert s["status"] == "unauthorized" and len(spy.requests) == 1
    spy = Spy(lambda r: httpx.Response(503))
    collect_account(tmp_path / "f.sqlite3", signer=signer(), transport=httpx.MockTransport(spy))
    assert len(spy.requests) == 4  # one try per endpoint, no retries


def test_run_account_once_refuses_non_interactive(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit, match="interactively"):
        run_account_once(prompt=lambda m: "x", db_path=tmp_path / "g.sqlite3")


def test_no_credentials_anywhere_after_account_read(tmp_path, capsys):
    pub, sec = keys()
    dbp = tmp_path / "h.sqlite3"
    answers = iter([pub, sec])
    s = run_account_once(prompt=lambda m: next(answers), transport=httpx.MockTransport(handler), db_path=dbp,
                         require_tty=False)
    print(json.dumps(s))
    out = capsys.readouterr().out
    dump = "\n".join(sqlite3.connect(dbp).iterdump())
    blob = dbp.read_bytes()
    for secret in (pub, sec):
        assert secret not in out and secret not in dump and secret.encode() not in blob
    assert "dmar ed25519" not in dump
