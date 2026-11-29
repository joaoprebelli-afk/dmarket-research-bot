import httpx
import pytest

from dmr.gateway import BlockedRequest, DMarketSigner, Gateway, check_allowed

# Every state-changing endpoint in DMarket's Trading API spec (docs.dmarket.com/v1/trading.swagger.json).
TRADE_ENDPOINTS = [
    ("PATCH", "/exchange/v1/offers-buy"),
    ("POST", "/exchange/v1/withdraw-assets"),
    ("POST", "/marketplace-api/v1/deposit-assets"),
    ("POST", "/marketplace-api/v1/user-inventory/sync"),
    ("POST", "/marketplace-api/v1/user-targets/create"),
    ("POST", "/marketplace-api/v1/user-targets/delete"),
    ("POST", "/marketplace-api/v2/offers:batchCreate"),
    ("POST", "/marketplace-api/v2/offers:batchUpdate"),
    ("POST", "/marketplace-api/v2/offers:batchDelete"),
    ("POST", "/marketplace-api/v2/p2p/deals/abc:accept"),
    ("POST", "/marketplace-api/v2/p2p/deals/abc:decline"),
    ("POST", "/marketplace-api/v2/p2p/deals/abc:cancel"),
    ("POST", "/marketplace-api/v2/p2p/deals/abc:createTrade"),
]

# Read endpoints that exist but are deliberately NOT allowlisted (account/deal data not needed).
NON_ALLOWLISTED_GETS = [
    "/account/v1/user",
    "/account/v1/balance",
    "/marketplace-api/v2/user/offers",
    "/marketplace-api/v2/user/targets",
    "/marketplace-api/v2/p2p/deals",
    "/exchange/v1/market/items",
]


class Recorder:
    def __init__(self, status=200, json=None):
        self.requests: list[httpx.Request] = []
        self.status, self.json = status, json if json is not None else {}

    def __call__(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, json=self.json)


def gw(rec, **kw):
    return Gateway(transport=httpx.MockTransport(rec), sleep=lambda s: None, **kw)


@pytest.mark.parametrize("method,path", TRADE_ENDPOINTS)
def test_trade_endpoints_blocked(method, path):
    with pytest.raises(BlockedRequest):
        check_allowed(method, path)


@pytest.mark.parametrize("method,path", TRADE_ENDPOINTS)
def test_trade_endpoints_blocked_even_as_get(method, path):
    rec = Recorder()
    with gw(rec) as g, pytest.raises(BlockedRequest):
        g.get(path)
    assert rec.requests == []


@pytest.mark.parametrize("path", NON_ALLOWLISTED_GETS)
def test_non_allowlisted_reads_blocked(path):
    rec = Recorder()
    with gw(rec) as g, pytest.raises(BlockedRequest):
        g.get(path)
    assert rec.requests == []


def test_gateway_has_no_write_methods():
    for name in ("post", "put", "patch", "delete", "request", "send"):
        assert not hasattr(Gateway, name)


def test_underlying_client_hook_blocks_writes():
    """Even if someone bypasses Gateway.get and uses the private client, the request hook blocks it."""
    rec = Recorder()
    with gw(rec) as g:
        with pytest.raises(BlockedRequest):
            g._client.post("/marketplace-api/v2/offers:batchCreate", json={})
        with pytest.raises(BlockedRequest):
            g._client.patch("/exchange/v1/offers-buy", json={})
        with pytest.raises(BlockedRequest):
            g._client.get("https://evil.example.com/marketplace-api/v2/offers")
    assert rec.requests == []


@pytest.mark.parametrize("path", [
    "/marketplace-api/v2/offers/../../exchange/v1/offers-buy",
    "/marketplace-api/v1/targets-by-title/a8db/%2e%2e%2fexchange",
    "/marketplace-api/v2/offers?x=1",
    "//api.dmarket.com/marketplace-api/v2/offers",
    "/marketplace-api/v1/targets-by-title/9a92/x",   # non-CS2 game
    "/marketplace-api/v2/offersX",
])
def test_path_tricks_blocked(path):
    with pytest.raises(BlockedRequest):
        check_allowed("GET", path)


def test_allowed_get_passes_and_sends_get_only():
    rec = Recorder(json={"items": []})
    with gw(rec) as g:
        r = g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "title": "AK-47 | Redline (Field-Tested)", "limit": 5})
    assert r.status_code == 200
    (req,) = rec.requests
    assert req.method == "GET" and req.url.host == "api.dmarket.com" and req.url.scheme == "https"
    assert b"title=AK-47%20%7C%20Redline%20%28Field-Tested%29" in req.url.raw_path


def test_no_redirect_following():
    def handler(request):
        return httpx.Response(302, headers={"Location": "https://api.dmarket.com/exchange/v1/offers-buy"})
    with Gateway(transport=httpx.MockTransport(handler), sleep=lambda s: None) as g:
        r = g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
    assert r.status_code == 302


def test_retries_429_then_succeeds():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429 if len(calls) < 3 else 200, json={})
    slept = []
    with Gateway(transport=httpx.MockTransport(handler), sleep=slept.append) as g:
        assert g.get("/trade-aggregator/v1/last-sales", {"gameId": "a8db", "title": "x"}).status_code == 200
    assert len(calls) == 3 and len(slept) >= 2


def test_unsigned_by_default_sends_no_auth_headers():
    rec = Recorder()
    with gw(rec) as g:
        assert not g.signed
        g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
    assert not any(h.lower().startswith("x-") for h in rec.requests[0].headers)


def test_signing_with_throwaway_key_verifies():
    """Uses a freshly generated key -- never a real credential."""
    from nacl.signing import SigningKey

    sk = SigningKey.generate()
    signer = DMarketSigner(sk.verify_key.encode().hex(), bytes(sk).hex() + sk.verify_key.encode().hex())
    assert "redacted" in repr(signer)
    rec = Recorder()
    with gw(rec, signer=signer) as g:
        g.get("/marketplace-api/v1/targets-by-title/a8db/AK-47%20%7C%20Redline%20%28Field-Tested%29")
    h = rec.requests[0].headers
    assert h["X-Request-Sign"].startswith("dmar ed25519 ")
    msg = f"GET/marketplace-api/v1/targets-by-title/a8db/AK-47 | Redline (Field-Tested){h['X-Sign-Date']}".encode()
    sk.verify_key.verify(msg, bytes.fromhex(h["X-Request-Sign"].removeprefix("dmar ed25519 ")))


def test_call_log_excludes_secrets():
    from nacl.signing import SigningKey

    sk = SigningKey.generate()
    signer = DMarketSigner(sk.verify_key.encode().hex(), bytes(sk).hex())
    records = []
    with gw(Recorder(), signer=signer, on_call=records.append) as g:
        g.get("/marketplace-api/v2/offers", {"gameId": "a8db", "limit": 1})
    dumped = repr(records)
    assert bytes(sk).hex() not in dumped and sk.verify_key.encode().hex() not in dumped
