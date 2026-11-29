"""DMarket fee and net-edge calculations (integer cents).

DMarket's GET /exchange/v1/customized-fees returns `defaultFee {fraction, minAmount}` and per-title
`reducedFees [{title, fraction, minPrice, maxPrice, expiresAt}]`. Until that endpoint has been read
with a key, the schedule in config.py is a conservative PLACEHOLDER flagged verified=False.

Assumptions (from the spec, not yet confirmed against live data):
- fraction is a decimal string in [0, 1]; minAmount, minPrice and maxPrice are integer cents;
- expiresAt is a unix timestamp (seconds; values that look like milliseconds are converted);
- the default minAmount also applies to reduced fees (conservative: never lowers the fee);
- if several reduced fees match, the HIGHEST fraction is used (conservative).
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .money import bps, fraction_of


class FeeParseError(ValueError):
    pass


@dataclass(frozen=True)
class FeeSchedule:
    fraction: str          # seller fee as a fraction string, e.g. "0.10"
    min_amount_cents: int  # minimum fee in cents
    source: str
    verified: bool

    def seller_fee(self, price_cents: int) -> int:
        if price_cents <= 0:
            raise ValueError("price must be positive")
        return max(fraction_of(price_cents, self.fraction), self.min_amount_cents)


@dataclass(frozen=True)
class ReducedFee:
    title: str
    fraction: str
    min_price_cents: int
    max_price_cents: int
    expires_at: int  # unix seconds


@dataclass(frozen=True)
class FeeBook:
    default: FeeSchedule
    reduced: tuple[ReducedFee, ...] = ()

    def schedule_for(self, title: str, price_cents: int, now_ts: int) -> FeeSchedule:
        hits = [r for r in self.reduced
                if r.title == title and r.min_price_cents <= price_cents <= r.max_price_cents and now_ts < r.expires_at]
        if not hits:
            return self.default
        worst = max(hits, key=lambda r: Decimal(r.fraction))
        return FeeSchedule(worst.fraction, self.default.min_amount_cents,
                           f"{self.default.source}:reduced", self.default.verified)


def _fraction(v) -> str:
    if not isinstance(v, str):
        raise FeeParseError("fraction must be a string")
    try:
        d = Decimal(v.strip())
    except InvalidOperation:
        raise FeeParseError(f"invalid fraction {v!r}") from None
    if not d.is_finite() or not 0 <= d <= 1:
        raise FeeParseError(f"fraction out of range {v!r}")
    return str(d)


def _int(v, name: str) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, str)) or not str(v).isdigit():
        raise FeeParseError(f"{name} must be a non-negative integer")
    return int(v)


def _expiry_seconds(v) -> int:
    ts = _int(v, "expiresAt")
    if ts == 0:
        raise FeeParseError("expiresAt must be positive")
    return ts // 1000 if ts > 10**12 else ts


def parse_fees(payload: dict, source: str = "dmarket:customized-fees") -> tuple[FeeBook, int]:
    """Return (FeeBook, skipped_reduced_count). An invalid defaultFee raises FeeParseError."""
    if not isinstance(payload, dict) or "defaultFee" not in payload or "reducedFees" not in payload:
        raise FeeParseError("missing defaultFee/reducedFees")
    d = payload["defaultFee"]
    if not isinstance(d, dict):
        raise FeeParseError("defaultFee must be an object")
    default = FeeSchedule(_fraction(d.get("fraction")), _int(d.get("minAmount"), "minAmount"), source, True)
    reduced, skipped = [], 0
    for r in payload["reducedFees"] or []:
        try:
            title = r["title"]
            if not isinstance(title, str) or not title:
                raise FeeParseError("title")
            lo, hi = _int(r["minPrice"], "minPrice"), _int(r["maxPrice"], "maxPrice")
            if lo > hi:
                raise FeeParseError("minPrice > maxPrice")
            reduced.append(ReducedFee(title, _fraction(r["fraction"]), lo, hi, _expiry_seconds(r["expiresAt"])))
        except (FeeParseError, KeyError, TypeError):
            skipped += 1
    return FeeBook(default, tuple(reduced)), skipped


@dataclass(frozen=True)
class Edge:
    buy_cents: int
    sell_cents: int
    seller_fee_cents: int
    slippage_cents: int
    net_cents: int
    net_bps: int
    fees_verified: bool


def net_edge(buy_cents: int, sell_cents: int, fees: FeeSchedule, slippage_cents: int = 0) -> Edge:
    """Round trip inside DMarket: buy at an ask, resell at sell_cents, pay seller fee.

    Buyer-side fee is 0: DMarket's spec for buying offers says the fee is taken from the seller.
    """
    if buy_cents <= 0 or sell_cents <= 0 or slippage_cents < 0:
        raise ValueError("invalid prices")
    fee = fees.seller_fee(sell_cents)
    net = sell_cents - fee - slippage_cents - buy_cents
    return Edge(buy_cents, sell_cents, fee, slippage_cents, net, bps(net, buy_cents), fees.verified)
