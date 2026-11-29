"""Read-only HTTP gateway: the ONLY network path in this project (enforced by tests/test_static.py).

Every request is checked against an explicit (method, path) allowlist before it is sent,
and again inside an httpx request hook (defense in depth). GET is permitted for the listed read
endpoints. POST is permitted for exactly ONE read-only query, aggregated-prices, and only with a
body that passes a strict schema (CS2, includeP2p=false, <=100 titles, no extra fields).
Endpoints are grouped into two profiles that are never mixed: MARKET (the default) and ACCOUNT_READ
(own inventory, own listings, balance, own closed sales), which must be requested explicitly.
Only https://api.dmarket.com is reachable, and redirects are not followed. A gateway can be
narrowed to a subset of endpoints and given a hard call budget and wall-clock deadline.
"""
import json
import random
import re
import time
from dataclasses import dataclass
from typing import Callable, Iterable
from urllib.parse import quote, unquote, urlencode

import httpx

from . import config

ALLOWED_SCHEME = "https"
ALLOWED_HOST = "api.dmarket.com"
BASE_URL = f"{ALLOWED_SCHEME}://{ALLOWED_HOST}"

# Explicit allowlist. Anything not listed here is blocked, including every trading endpoint.
ALLOWLIST: dict[str, tuple[str, re.Pattern]] = {
    "offers": ("GET", re.compile(r"^/marketplace-api/v2/offers$")),                        # market asks
    "targets": ("GET", re.compile(r"^/marketplace-api/v1/targets-by-title/a8db/[^/]+$")),   # buy orders
    "last_sales": ("GET", re.compile(r"^/trade-aggregator/v1/last-sales$")),                # executed sales
    "fees": ("GET", re.compile(r"^/exchange/v1/customized-fees$")),                         # fee schedule
    "aggregated_prices": ("POST", re.compile(r"^/marketplace-api/v1/aggregated-prices$")),  # read-only query via POST
    # ACCOUNT_READ profile only (never in the default MARKET profile):
    "inventory": ("GET", re.compile(r"^/marketplace-api/v2/user/inventory$")),              # own inventory
    "user_offers": ("GET", re.compile(r"^/marketplace-api/v2/user/offers$")),               # own active listings
    "balance": ("GET", re.compile(r"^/account/v1/balance$")),                               # USD balance
    "closed_offers": ("GET", re.compile(r"^/marketplace-api/v1/user-offers/closed$")),      # own closed sales + fees
}
assert config.MARKET_ENDPOINTS | config.ACCOUNT_READ_ENDPOINTS == ALLOWLIST.keys()
assert not config.MARKET_ENDPOINTS & config.ACCOUNT_READ_ENDPOINTS

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_BODY_BYTES = 64 * 1024

# Re-exported so no other module needs to import httpx (see tests/test_static.py).
NetworkError = httpx.HTTPError


class BlockedRequest(PermissionError):
    """Raised when a request is not on the read-only allowlist."""


class BudgetExceeded(RuntimeError):
    """Raised before sending when the call budget or the wall-clock deadline is used up."""


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise BlockedRequest("duplicate keys in request body")
    return dict(pairs)


def validate_aggregated_prices_body(raw: bytes) -> dict:
    """Strict schema for POST /marketplace-api/v1/aggregated-prices. Raises BlockedRequest on any deviation.

    {"filter": {"game": "a8db", "titles": [1..100 unique titles], "includeP2p": false},
     "limit": "1".."100", optional "cursor": str}
    """
    if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > MAX_BODY_BYTES:
        raise BlockedRequest("aggregated-prices body missing or too large")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError):
        raise BlockedRequest("aggregated-prices body is not valid JSON") from None
    if not isinstance(body, dict):
        raise BlockedRequest("aggregated-prices body must be an object")
    if not {"filter", "limit"} <= body.keys() or not body.keys() <= {"filter", "limit", "cursor"}:
        raise BlockedRequest(f"aggregated-prices body has wrong fields: {sorted(body)}")
    f = body["filter"]
    if not isinstance(f, dict) or set(f) != {"game", "titles", "includeP2p"}:
        raise BlockedRequest("aggregated-prices filter must have exactly game, titles, includeP2p")
    if f["game"] != config.GAME_ID_CS2:
        raise BlockedRequest("aggregated-prices game must be a8db (CS2)")
    if f["includeP2p"] is not False:
        raise BlockedRequest("aggregated-prices includeP2p must be false (P2P is out of scope)")
    titles = f["titles"]
    if not isinstance(titles, list) or not 1 <= len(titles) <= 100:
        raise BlockedRequest("aggregated-prices titles must be a list of 1..100")
    for t in titles:
        if not isinstance(t, str) or not 1 <= len(t) <= 200 or t != t.strip() or any(ord(c) < 32 for c in t):
            raise BlockedRequest("aggregated-prices title is invalid")
    if len(set(titles)) != len(titles):
        raise BlockedRequest("aggregated-prices titles must be unique")
    limit = body["limit"]
    if not isinstance(limit, str) or not limit.isdigit() or not 1 <= int(limit) <= 100:
        raise BlockedRequest("aggregated-prices limit must be a string 1..100")
    if "cursor" in body and (not isinstance(body["cursor"], str) or len(body["cursor"]) > 500):
        raise BlockedRequest("aggregated-prices cursor is invalid")
    return body


BODY_VALIDATORS: dict[str, Callable[[bytes], dict]] = {"aggregated_prices": validate_aggregated_prices_body}


def check_allowed(method: str, path: str, endpoints: Iterable[str] | None = None, body: bytes = b"") -> None:
    m = method.upper()
    if m not in ("GET", "POST"):
        raise BlockedRequest(f"method {m} is never allowed (read-only gateway)")
    if "?" in path or "#" in path:
        raise BlockedRequest("pass query params separately, not inside the path")
    decoded = unquote(path)
    if ".." in decoded or "//" in path or "\\" in decoded:
        raise BlockedRequest(f"suspicious path: {path!r}")
    names = config.MARKET_ENDPOINTS if endpoints is None else endpoints
    matched =[n for n in names if m == ALLOWLIST[n][0] and ALLOWLIST[n][1].match(path)]
    if not matched:
        raise BlockedRequest(f"{m} {path} is not on the allowlist")
    if m == "GET":
        if body:
            raise BlockedRequest("GET requests must not carry a body")
        return
    validator = BODY_VALIDATORS.get(matched[0])
    if validator is None:  # a POST entry without a body schema is never sendable
        raise BlockedRequest(f"POST {path} has no body validator")
    validator(body)


def check_url(method: str, url: httpx.URL, endpoints: Iterable[str] | None = None, body: bytes = b"") -> None:
    if url.scheme != ALLOWED_SCHEME or url.host != ALLOWED_HOST or url.port not in (None, 443):
        raise BlockedRequest(f"host not allowed: {url.scheme}://{url.host}")
    raw = url.raw_path.decode("ascii")
    path, _, query = raw.partition("?")
    if method.upper() == "POST" and query:
        raise BlockedRequest("POST requests must not carry a query string")
    check_allowed(method, path, endpoints, body)


class DMarketSigner:
    """Ed25519 request signer. Keys are held only in memory and never logged or repr'd.

    Construction fails closed unless the public key matches the one derived from the secret.
    Error messages never include key material.
    """

    def __init__(self, public_key_hex: str, secret_key_hex: str):
        from nacl.signing import SigningKey

        try:
            public = bytes.fromhex(public_key_hex.strip())
            secret = bytes.fromhex(secret_key_hex.strip())
        except ValueError:
            raise ValueError("keys must be hex strings") from None
        if len(public) != 32:
            raise ValueError("public key must be 32 bytes (64 hex chars)")
        if len(secret) not in (32, 64):
            raise ValueError("secret key must be 32 or 64 bytes (64 or 128 hex chars)")
        sk = SigningKey(secret[:32])
        derived = sk.verify_key.encode()
        if derived != public or (len(secret) == 64 and secret[32:] != public):
            raise ValueError("public key does not match secret key")
        self._public = public.hex()
        self._sk = sk

    def __repr__(self) -> str:
        return "DMarketSigner(<redacted>)"

    def headers(self, method: str, signed_target: str, body: str, ts: int) -> dict[str, str]:
        msg = f"{method.upper()}{signed_target}{body}{ts}".encode()
        sig = self._sk.sign(msg).signature.hex()
        return {"X-Api-Key": self._public, "X-Sign-Date": str(ts), "X-Request-Sign": f"dmar ed25519 {sig}"}


@dataclass
class CallRecord:
    ts: float
    method: str
    path: str
    status: int | None
    latency_ms: int
    error: str | None = None


class Gateway:
    def __init__(
        self,
        transport: httpx.BaseTransport | None = None,
        signer: DMarketSigner | None = None,
        on_call: Callable[[CallRecord], None] | None = None,
        max_rps: float = config.MAX_RPS,
        max_retries: int = config.MAX_RETRIES,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        endpoints: Iterable[str] | None = None,
        max_calls: int | None = None,
        deadline_s: float | None = None,
    ):
        self._endpoints = config.MARKET_ENDPOINTS if endpoints is None else frozenset(endpoints)
        if not self._endpoints <= ALLOWLIST.keys():
            raise ValueError("unknown endpoint names")
        if self._endpoints & config.MARKET_ENDPOINTS and self._endpoints & config.ACCOUNT_READ_ENDPOINTS:
            raise ValueError("market and account endpoints cannot be mixed in one gateway")
        self._client = httpx.Client(
            base_url=BASE_URL,
            transport=transport,
            timeout=config.TIMEOUT_S,
            follow_redirects=False,
            headers={"Accept": "application/json", "User-Agent": "dmr-research/0.1 (read-only)"},
            event_hooks={"request": [self._hook]},
        )
        self._signer = signer
        self._on_call = on_call or (lambda r: None)
        self._min_interval = 1.0 / max_rps
        self._max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._last = -1e9
        self._max_calls = max_calls
        self._deadline = None if deadline_s is None else clock() + deadline_s
        self.calls_sent = 0

    def _hook(self, request: httpx.Request) -> None:
        try:
            body = request.content
        except httpx.RequestNotRead:
            raise BlockedRequest("streaming request bodies are not allowed") from None
        check_url(request.method, request.url, self._endpoints, body)

    def close(self) -> None:
        self._client.close()
        self._signer = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def signed(self) -> bool:
        return self._signer is not None

    def _remaining_s(self) -> float | None:
        return None if self._deadline is None else self._deadline - self._clock()

    def _check_budget(self) -> None:
        if self._max_calls is not None and self.calls_sent >= self._max_calls:
            raise BudgetExceeded(f"call budget of {self._max_calls} used up")
        rem = self._remaining_s()
        if rem is not None and rem <= 0:
            raise BudgetExceeded("wall-clock deadline reached")

    def _wait(self, seconds: float) -> None:
        rem = self._remaining_s()
        if rem is not None and seconds >= rem:
            raise BudgetExceeded("wall-clock deadline reached")
        if seconds > 0:
            self._sleep(seconds)

    def _throttle(self) -> None:
        self._wait(self._last + self._min_interval - self._clock())
        self._last = self._clock()

    def get(self, path: str, params: dict | None = None) -> httpx.Response:
        check_allowed("GET", path, self._endpoints)
        query = urlencode([(k, v) for k, v in (params or {}).items() if v is not None], quote_via=quote)
        return self._send("GET", path, query, b"")

    def read_post(self, path: str, body: dict) -> httpx.Response:
        """POST for read-only queries only. The body must pass the endpoint's schema validator."""
        raw = json.dumps(body, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        check_allowed("POST", path, self._endpoints, raw)
        return self._send("POST", path, "", raw)

    def _send(self, method: str, path: str, query: str, body: bytes) -> httpx.Response:
        target = path + (f"?{query}" if query else "")
        for attempt in range(self._max_retries + 1):
            self._check_budget()
            self._throttle()
            self._check_budget()
            headers = {"Content-Type": "application/json"} if body else {}
            if self._signer:
                signed_target = unquote(path) + (f"?{query}" if query else "")
                headers.update(self._signer.headers(method, signed_target, body.decode("ascii"), int(time.time())))
            rem = self._remaining_s()
            timeout = config.TIMEOUT_S if rem is None else max(0.1, min(config.TIMEOUT_S, rem))
            self.calls_sent += 1
            t0 = time.perf_counter()
            try:
                resp = self._client.request(method, target, headers=headers, content=body or None, timeout=timeout)
            except BlockedRequest:
                raise
            except httpx.TransportError as e:
                self._on_call(CallRecord(time.time(), method, path, None, int((time.perf_counter() - t0) * 1000), type(e).__name__))
                if attempt == self._max_retries:
                    raise
                self._wait(self._backoff(attempt, None))
                continue
            self._on_call(CallRecord(time.time(), method, path, resp.status_code, int((time.perf_counter() - t0) * 1000)))
            if resp.status_code in RETRY_STATUSES and attempt < self._max_retries:
                self._wait(self._backoff(attempt, resp.headers.get("Retry-After")))
                continue
            return resp
        raise AssertionError("unreachable")

    @staticmethod
    def _backoff(attempt: int, retry_after: str | None) -> float:
        if retry_after and retry_after.isdigit():
            return min(float(retry_after), 30.0)
        return min(2.0 ** attempt + random.uniform(0, 0.5), 30.0)
