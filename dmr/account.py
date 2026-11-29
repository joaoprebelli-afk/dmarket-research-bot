"""Read-only account adapter (ACCOUNT_READ profile): own inventory, own listings, balance, own closed sales.

No method here changes the account. Parsing follows the examples in DMarket's Trading API spec.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from . import config
from .gateway import Gateway
from .money import MoneyError, cents_from_dollars, cents_from_str

if TYPE_CHECKING:  # type hints only; all networking lives in gateway.py
    import httpx

INVENTORY_PATH = "/marketplace-api/v2/user/inventory"
USER_OFFERS_PATH = "/marketplace-api/v2/user/offers"
BALANCE_PATH = "/account/v1/balance"
CLOSED_OFFERS_PATH = "/marketplace-api/v1/user-offers/closed"


@dataclass(frozen=True)
class InventoryItem:
    asset_id: str           # DMarket item id (attributes.id)
    title: str
    steam_asset_id: str | None
    in_market: bool | None
    tradable: bool | None
    sale_restricted: bool | None
    unlock_at: str | None


@dataclass(frozen=True)
class UserOffer:
    offer_id: str
    asset_id: str
    title: str
    offer_type: str | None
    price_cents: int


@dataclass(frozen=True)
class Balance:
    usd_cents: int               # `usd`: total usable to buy on the Marketplace
    usd_withdrawable_cents: int  # `usdAvailableToWithdraw`: part that can be withdrawn; informational only


@dataclass(frozen=True)
class ClosedOffer:
    offer_id: str
    asset_id: str | None
    title: str
    price_cents: int
    fee_cents: int | None
    fee_percent: str | None
    status: str | None
    closed_at: str | None


class AccountParseError(ValueError):
    pass


def _asset(attrs: dict) -> tuple[str, str]:
    asset_id, title = attrs.get("id"), attrs.get("title")
    if not isinstance(asset_id, str) or not asset_id or not isinstance(title, str) or not title:
        raise AccountParseError("item without id/title")
    return asset_id, title


def parse_inventory(payload: dict) -> tuple[list[InventoryItem], str]:
    out = []
    for it in payload.get("items") or []:
        a = it.get("attributes") or {}
        asset_id, title = _asset(a)
        out.append(InventoryItem(asset_id, title, a.get("steamAssetId"), it.get("inMarket"), a.get("tradable"),
                                 a.get("saleRestricted"), a.get("unlockDate")))
    return out, payload.get("cursor") or ""


def parse_user_offers(payload: dict) -> tuple[list[UserOffer], str]:
    out = []
    for it in payload.get("items") or []:
        a = it.get("attributes") or {}
        asset_id, title = _asset(a)
        out.append(UserOffer(str(it["offerId"]), asset_id, title, it.get("offerType"), cents_from_str(it["priceCents"])))
    return out, payload.get("cursor") or ""


def parse_balance(payload: dict) -> Balance:
    """Balance amounts are integer cents strings ("coins")."""
    try:
        return Balance(cents_from_str(payload["usd"]), cents_from_str(payload["usdAvailableToWithdraw"]))
    except (KeyError, MoneyError) as e:
        raise AccountParseError(f"invalid balance: {e}") from None


def _dollars(m) -> int | None:
    """marketplaceMoney {Currency, Amount}: Amount is DOLLARS as a JSON number (e.g. 0.5 = 50 cents)."""
    if not m:
        return None
    if m.get("Currency", "USD") != "USD":
        raise AccountParseError("unexpected currency")
    amt = m.get("Amount")
    if isinstance(amt, bool) or not isinstance(amt, (int, float, str)):
        raise AccountParseError("invalid amount")
    try:
        return cents_from_dollars(str(Decimal(str(amt))))
    except (InvalidOperation, MoneyError):
        raise AccountParseError("invalid amount") from None


def _ts(v) -> str | None:
    if v in (None, "", "0"):
        return None
    return datetime.fromtimestamp(int(v), timezone.utc).isoformat(timespec="seconds")


def parse_closed_offers(payload: dict) -> tuple[list[ClosedOffer], str]:
    out = []
    for t in payload.get("Trades") or []:
        fee = t.get("Fee") or {}
        out.append(ClosedOffer(
            offer_id=str(t["OfferID"]), asset_id=t.get("AssetID") or None, title=str(t.get("Title") or ""),
            price_cents=_dollars(t.get("Price")) or 0, fee_cents=_dollars(fee.get("Amount")),
            fee_percent=fee.get("Percent"), status=t.get("Status"), closed_at=_ts(t.get("OfferClosedAt")),
        ))
    return out, payload.get("Cursor") or ""


class AccountClient:
    """Wraps a Gateway that MUST be narrowed to config.ACCOUNT_READ_ENDPOINTS."""

    def __init__(self, gateway: Gateway):
        self.gw = gateway

    def inventory(self, cursor: str = "") -> "httpx.Response":
        return self.gw.get(INVENTORY_PATH, {"gameId": config.GAME_ID_CS2, "limit": config.ACCOUNT_PAGE_SIZE,
                                            "cursor": cursor or None})

    def user_offers(self, cursor: str = "") -> "httpx.Response":
        return self.gw.get(USER_OFFERS_PATH, {"gameId": config.GAME_ID_CS2, "limit": config.ACCOUNT_PAGE_SIZE,
                                              "cursor": cursor or None})

    def balance(self) -> "httpx.Response":
        return self.gw.get(BALANCE_PATH)

    def closed_offers(self, cursor: str = "") -> "httpx.Response":
        return self.gw.get(CLOSED_OFFERS_PATH, {"Limit": config.ACCOUNT_PAGE_SIZE, "Cursor": cursor or None})
