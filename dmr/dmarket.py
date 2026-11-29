"""DMarket read-only market adapter: raw JSON in, typed records out.

Scope: the traditional DMarket Marketplace only (offers held by DMarket bots). P2P listings are
never requested and are dropped if they appear in a response.
"""
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from urllib.parse import quote

from . import config
from .gateway import Gateway
from .matching import normalize_float_part
from .money import MoneyError, cents_from_dollars, cents_from_str

if TYPE_CHECKING:  # type hints only; all networking lives in gateway.py
    import httpx

OFFERS_PATH = "/marketplace-api/v2/offers"
LAST_SALES_PATH = "/trade-aggregator/v1/last-sales"
FEES_PATH = "/exchange/v1/customized-fees"
AGGREGATED_PRICES_PATH = "/marketplace-api/v1/aggregated-prices"

OFFER_TYPE = "dmarket"  # traditional marketplace only; P2P is out of scope


def targets_path(title: str, game_id: str = config.GAME_ID_CS2) -> str:
    return f"/marketplace-api/v1/targets-by-title/{game_id}/{quote(title, safe='')}"


@dataclass(frozen=True)
class Offer:
    offer_id: str
    title: str
    offer_type: str
    price_cents: int
    float_value: str | None
    float_part: str | None   # normalized bucket, e.g. "FT-2"
    paint_seed: int | None
    phase: str               # lowercase Doppler phase, "" for non-Doppler
    stickers: int
    trade_lock_days: int | None
    created_at: str | None


@dataclass(frozen=True)
class Bid:
    title: str
    price_cents: int
    amount: int
    attrs: dict


@dataclass(frozen=True)
class Sale:
    title: str
    price_cents: int
    sold_at: str
    tx_type: str | None
    float_value: str | None
    paint_seed: int | None
    dedup_key: str


@dataclass(frozen=True)
class AggregatedPrice:
    title: str
    offer_best_cents: int | None
    offer_count: int
    order_best_cents: int | None
    order_count: int


def parse_offers(payload: dict, title: str) -> tuple[list[Offer], int, int]:
    """Return (offers, dropped_inexact_title, dropped_non_dmarket).

    The API's `title` filter is a case-insensitive prefix match, so exact matching is enforced here.
    Any row whose offerType is not exactly "dmarket" (P2P or missing) is dropped.
    """
    out, inexact, non_dm = [], 0, 0
    for it in payload.get("items") or []:
        attrs = it.get("attributes") or {}
        if it.get("offerType") != OFFER_TYPE:
            non_dm += 1
            continue
        if attrs.get("title") != title:
            inexact += 1
            continue
        cs2 = attrs.get("cs2") or {}
        out.append(Offer(
            offer_id=str(it["offerId"]),
            title=title,
            offer_type=OFFER_TYPE,
            price_cents=cents_from_str(it["priceCents"]),
            float_value=cs2.get("float") or None,
            float_part=normalize_float_part(cs2.get("floatPart")),
            paint_seed=cs2.get("paintSeed"),
            phase=cs2.get("phase") or "",
            stickers=len(cs2.get("stickers") or []),
            trade_lock_days=attrs.get("tradeLockDays"),
            created_at=it.get("createdAt"),
        ))
    return out, inexact, non_dm


def parse_targets(payload: dict, title: str) -> list[Bid]:
    """Targets prices are integer cents strings (e.g. "155000" = $1,550.00 per the API spec)."""
    return [
        Bid(title=title, price_cents=cents_from_str(o["price"]), amount=int(o.get("amount") or 0),
            attrs=o.get("attributes") or {})
        for o in payload.get("orders") or []
        if o.get("title", title) == title
    ]


def parse_sales(payload: dict, title: str) -> list[Sale]:
    """last-sales prices are DOLLAR strings (e.g. "15.99"); dates are unix-seconds strings."""
    out = []
    for s in payload.get("sales") or []:
        price = cents_from_dollars(s["price"])
        ts = int(s["date"])
        oa = s.get("offerAttributes") or {}
        fv = oa.get("floatValue")
        fv = repr(fv) if isinstance(fv, float) else (str(fv) if fv is not None else None)
        key_src = f"{title}|{ts}|{price}|{fv}|{oa.get('paintSeed')}|{s.get('txOperationType')}"
        out.append(Sale(
            title=title, price_cents=price,
            sold_at=datetime.fromtimestamp(ts, timezone.utc).isoformat(),
            tx_type=s.get("txOperationType"), float_value=fv, paint_seed=oa.get("paintSeed"),
            dedup_key=hashlib.sha256(key_src.encode()).hexdigest(),
        ))
    return out


def _money(m) -> int | None:
    """commonMoney {Currency, Amount}: Amount is integer cents. Missing/zero means no price."""
    if not m:
        return None
    cur = m.get("Currency", m.get("currency", "USD"))
    if cur != "USD":
        raise MoneyError(f"unexpected currency {cur!r}")
    amt = m.get("Amount", m.get("amount"))
    if amt in (None, "", "0", 0):
        return None
    return cents_from_str(str(amt))


def parse_aggregated(payload: dict, titles) -> list[AggregatedPrice]:
    """Only rows whose title exactly equals a requested title are kept."""
    wanted = set(titles)
    out = []
    for r in payload.get("aggregatedPrices") or []:
        if r.get("title") not in wanted:
            continue
        out.append(AggregatedPrice(
            title=r["title"],
            offer_best_cents=_money(r.get("offerBestPrice")),
            offer_count=int(r.get("offerCount") or 0),
            order_best_cents=_money(r.get("orderBestPrice")),
            order_count=int(r.get("orderCount") or 0),
        ))
    return out


def aggregated_body(titles, cursor: str | None = None) -> dict:
    body = {"filter": {"game": config.GAME_ID_CS2, "titles": list(titles), "includeP2p": False}, "limit": "100"}
    if cursor:
        body["cursor"] = cursor
    return body


class DMarketClient:
    def __init__(self, gateway: Gateway):
        self.gw = gateway

    def offers(self, title: str, limit: int = 20) -> "httpx.Response":
        return self.gw.get(OFFERS_PATH, {"gameId": config.GAME_ID_CS2, "title": title, "limit": limit,
                                         "orderBy": "price", "orderDir": "asc", "offerType": OFFER_TYPE})

    def targets(self, title: str) -> "httpx.Response":
        return self.gw.get(targets_path(title))

    def last_sales(self, title: str, limit: int = 20) -> "httpx.Response":
        return self.gw.get(LAST_SALES_PATH, {"gameId": config.GAME_ID_CS2, "title": title, "limit": limit})

    def fees(self, limit: int = 100, offset: int = 0) -> "httpx.Response":
        return self.gw.get(FEES_PATH, {"gameId": config.GAME_ID_CS2, "offerType": OFFER_TYPE,
                                       "limit": limit, "offset": offset})

    def aggregated_prices(self, titles, cursor: str | None = None) -> "httpx.Response":
        return self.gw.read_post(AGGREGATED_PRICES_PATH, aggregated_body(titles, cursor))
