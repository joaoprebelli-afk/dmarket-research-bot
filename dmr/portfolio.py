"""Asset classification, the single trading guard, and the bot capital ledger.

Rules (user decisions, 2026-10-30):
- every asset on the account before operation starts is PERSONAL (baseline, frozen);
- any asset seen later without a bot purchase record is PERSONAL too (fail-safe);
- BOT_OWNED only via a bot purchase record (tx id), which cannot claim an already-known asset;
- MANUALLY_AUTHORIZED only via an interactive user command, with a minimum price and an expiry;
- the bot may act only on BOT_OWNED or valid MANUALLY_AUTHORIZED assets (`can_trade`);
- operating capital is fixed (config.OPERATING_CAPITAL_CENTS); personal sale proceeds never enter it.

SQLite triggers in schema.sql enforce the same rules a second time.
"""
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import config

PERSONAL, BOT_OWNED, MANUALLY_AUTHORIZED = "PERSONAL", "BOT_OWNED", "MANUALLY_AUTHORIZED"
TRADE_ACTIONS = frozenset({"list", "reprice", "sell", "delist"})
PRICED_ACTIONS = frozenset({"list", "reprice", "sell"})


class PortfolioError(ValueError):
    pass


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str


def _utc(ts: datetime | None = None) -> datetime:
    return (ts or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _event(con, asset_id, from_class, to_class, actor, reason, now: datetime) -> None:
    con.execute("INSERT INTO classification_events(asset_id, from_class, to_class, actor, reason, created_at) "
                "VALUES (?,?,?,?,?,?)", (asset_id, from_class, to_class, actor, reason, now.isoformat()))


def get_asset(con, asset_id: str):
    return con.execute("SELECT * FROM asset_registry WHERE asset_id=?", (asset_id,)).fetchone()


def has_baseline(con) -> bool:
    return con.execute("SELECT 1 FROM baseline WHERE id=1").fetchone() is not None


def create_baseline(con, run_id: int | None, items, complete: bool, now: datetime | None = None) -> bool:
    """Register every (asset_id, title) as PERSONAL and freeze the baseline. Returns False if one exists."""
    if has_baseline(con):
        return False
    now = _utc(now)
    items = sorted(set(items))
    if len({a for a, _ in items}) != len(items):
        raise PortfolioError("same asset id seen with different titles")
    digest = hashlib.sha256("\n".join(f"{a}|{t}" for a, t in items).encode()).hexdigest()
    with con:
        for asset_id, title in items:
            if get_asset(con, asset_id) is None:
                con.execute("INSERT INTO asset_registry(asset_id, title, classification, origin, first_seen_at, "
                            "updated_at) VALUES (?,?,?,?,?,?)",
                            (asset_id, title, PERSONAL, "baseline", now.isoformat(), now.isoformat()))
                _event(con, asset_id, None, PERSONAL, "system", "baseline", now)
        con.execute("INSERT INTO baseline(id, run_id, created_at, items, complete, sha256) VALUES (1,?,?,?,?,?)",
                    (run_id, now.isoformat(), len(items), int(complete), digest))
    return True


def register_seen(con, items, now: datetime | None = None) -> dict:
    """Assets not yet registered become PERSONAL ('discovered'). Never changes existing rows."""
    now = _utc(now)
    new, title_mismatch = 0, []
    with con:
        for asset_id, title in set(items):
            row = get_asset(con, asset_id)
            if row is None:
                con.execute("INSERT INTO asset_registry(asset_id, title, classification, origin, first_seen_at, "
                            "updated_at) VALUES (?,?,?,?,?,?)",
                            (asset_id, title, PERSONAL, "discovered", now.isoformat(), now.isoformat()))
                _event(con, asset_id, None, PERSONAL, "system", "discovered after baseline", now)
                new += 1
            elif row["title"] != title:
                title_mismatch.append(asset_id)
    return {"new_personal": new, "title_mismatch": sorted(title_mismatch)}


def authorize(con, asset_id: str, title: str, min_price_cents: int, days: int, now: datetime | None = None) -> None:
    """PERSONAL -> MANUALLY_AUTHORIZED. Call only after interactive user confirmation (see collect.py)."""
    now = _utc(now)
    row = get_asset(con, asset_id)
    if row is None or row["classification"] != PERSONAL:
        raise PortfolioError("only a registered PERSONAL asset can be authorized")
    if row["title"] != title:
        raise PortfolioError("title does not match the registered asset")
    if not isinstance(min_price_cents, int) or min_price_cents <= 0:
        raise PortfolioError("minimum price must be a positive number of cents")
    if not isinstance(days, int) or not 1 <= days <= config.AUTHORIZATION_MAX_DAYS:
        raise PortfolioError(f"validity must be 1..{config.AUTHORIZATION_MAX_DAYS} days")
    expires = now + timedelta(days=days)
    with con:
        _event(con, asset_id, PERSONAL, MANUALLY_AUTHORIZED, "user_cli",
               f"min_price_cents={min_price_cents} expires={expires.isoformat()}", now)
        con.execute("UPDATE asset_registry SET classification=?, auth_min_price_cents=?, auth_expires_at=?, "
                    "updated_at=? WHERE asset_id=?",
                    (MANUALLY_AUTHORIZED, min_price_cents, expires.isoformat(), now.isoformat(), asset_id))


def revoke(con, asset_id: str, now: datetime | None = None) -> None:
    """MANUALLY_AUTHORIZED -> PERSONAL (always allowed; it only adds protection)."""
    now = _utc(now)
    row = get_asset(con, asset_id)
    if row is None or row["classification"] != MANUALLY_AUTHORIZED:
        raise PortfolioError("asset is not MANUALLY_AUTHORIZED")
    with con:
        _event(con, asset_id, MANUALLY_AUTHORIZED, PERSONAL, "user_cli", "revoked", now)
        con.execute("UPDATE asset_registry SET classification=?, auth_min_price_cents=NULL, auth_expires_at=NULL, "
                    "updated_at=? WHERE asset_id=?", (PERSONAL, now.isoformat(), asset_id))


def can_trade(con, asset_id: str, title: str, action: str, price_cents: int | None = None,
              now: datetime | None = None) -> Decision:
    """The single guard any future executor must call before listing, repricing, selling or delisting.

    Fails closed: anything unknown, missing or malformed returns allowed=False.
    """
    try:
        if action not in TRADE_ACTIONS:
            return Decision(False, f"unknown action {action!r}")
        row = get_asset(con, asset_id)
        if row is None:
            return Decision(False, "asset not registered (treated as PERSONAL)")
        if row["title"] != title:
            return Decision(False, "title does not match the registered asset")
        cls = row["classification"]
        if cls == PERSONAL:
            return Decision(False, "PERSONAL asset is protected")
        if action in PRICED_ACTIONS and (not isinstance(price_cents, int) or isinstance(price_cents, bool)
                                         or price_cents <= 0):
            return Decision(False, "a positive integer price is required")
        if cls == BOT_OWNED:
            ok = con.execute("SELECT 1 FROM bot_purchases WHERE asset_id=? AND title=?", (asset_id, title)).fetchone()
            return Decision(True, "BOT_OWNED") if ok else Decision(False, "BOT_OWNED without purchase record")
        if cls == MANUALLY_AUTHORIZED:
            expires = row["auth_expires_at"]
            if not expires or _utc(now) >= datetime.fromisoformat(expires):
                return Decision(False, "authorization expired")
            if action in PRICED_ACTIONS and price_cents < (row["auth_min_price_cents"] or 0):
                return Decision(False, "price below the authorized minimum")
            if not row["auth_min_price_cents"]:
                return Decision(False, "authorization has no minimum price")
            return Decision(True, "MANUALLY_AUTHORIZED")
        return Decision(False, f"unknown classification {cls!r}")
    except Exception as e:  # fail closed on any unexpected state
        return Decision(False, f"guard error: {type(e).__name__}")


# ---- bot capital (real account; separate from paper trading) ---------------------------------

def bot_cash_cents(con) -> int:
    moved = con.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM capital_ledger").fetchone()[0]
    return config.OPERATING_CAPITAL_CENTS + moved


def open_exposure_cents(con) -> int:
    return con.execute(
        "SELECT COALESCE(SUM(p.cost_cents), 0) FROM bot_purchases p WHERE NOT EXISTS "
        "(SELECT 1 FROM capital_ledger l WHERE l.asset_id = p.asset_id AND l.kind = 'bot_sell')").fetchone()[0]


def can_spend(con, cost_cents: int) -> Decision:
    if not isinstance(cost_cents, int) or isinstance(cost_cents, bool) or cost_cents <= 0:
        return Decision(False, "cost must be a positive integer")
    if open_exposure_cents(con) + cost_cents > config.MAX_REAL_EXPOSURE_CENTS:
        return Decision(False, "would exceed maximum real exposure")
    if cost_cents > bot_cash_cents(con):
        return Decision(False, "insufficient bot capital")
    return Decision(True, "ok")


def register_bot_purchase(con, asset_id: str, title: str, tx_id: str, offer_id: str, cost_cents: int,
                          now: datetime | None = None) -> None:
    """Bookkeeping for a purchase made by a FUTURE, separately approved executor. Makes no network call.

    The only path to BOT_OWNED. Refuses assets that are already registered (e.g. PERSONAL ones).
    """
    now = _utc(now)
    if not tx_id or not offer_id:
        raise PortfolioError("a bot purchase needs a transaction id and an offer id")
    spend = can_spend(con, cost_cents)
    if not spend.allowed:
        raise PortfolioError(spend.reason)
    with con:
        con.execute("INSERT INTO bot_purchases(asset_id, title, tx_id, offer_id, cost_cents, bought_at) "
                    "VALUES (?,?,?,?,?,?)", (asset_id, title, tx_id, offer_id, cost_cents, now.isoformat()))
        con.execute("INSERT INTO asset_registry(asset_id, title, classification, origin, first_seen_at, updated_at) "
                    "VALUES (?,?,?,?,?,?)", (asset_id, title, BOT_OWNED, "bot_purchase", now.isoformat(),
                                             now.isoformat()))
        _event(con, asset_id, None, BOT_OWNED, "bot", f"purchase tx={tx_id}", now)
        con.execute("INSERT INTO capital_ledger(asset_id, kind, amount_cents, created_at) VALUES (?,?,?,?)",
                    (asset_id, "bot_buy", -cost_cents, now.isoformat()))


def capital_report(con, usd_cents: int | None, withdrawable_cents: int | None = None) -> dict:
    """Four separate figures (user definitions, 2026-10-30):

    1. marketplace_usable_cents  - DMarket `usd`: total balance usable to buy on the Marketplace.
    2. withdrawable_cents        - DMarket `usdAvailableToWithdraw`: the part that can be withdrawn.
                                   Informational only; NEVER subtracted from (1) or from bot capital.
    3. bot: operating capital (fixed, config) and current bot cash (capital + bot ledger).
    4. personal: personal cash = (1) - bot cash, plus personal skins (counted, not valued).

    `usable_not_withdrawable_cents` = (1) - (2) is reported without any assumption about its origin.
    """
    cash, exposure = bot_cash_cents(con), open_exposure_cents(con)
    counts = summary(con)["assets"]
    out = {
        "marketplace_usable_cents": usd_cents,
        "withdrawable_cents": withdrawable_cents,
        "usable_not_withdrawable_cents": None,
        "usable_not_withdrawable_origin": "unverified",
        "bot": {"operating_capital_cents": config.OPERATING_CAPITAL_CENTS, "cash_cents": cash,
                "open_exposure_cents": exposure, "max_exposure_cents": config.MAX_REAL_EXPOSURE_CENTS},
        "personal": {"cash_cents": None, "skins_personal": counts[PERSONAL],
                     "skins_manually_authorized": counts[MANUALLY_AUTHORIZED]},
        "alerts": [],
    }
    if usd_cents is not None:
        out["personal"]["cash_cents"] = usd_cents - cash
        if usd_cents < cash:
            out["alerts"].append("marketplace usable balance below bot cash: new bot purchases must stay blocked")
    if usd_cents is not None and withdrawable_cents is not None:
        out["usable_not_withdrawable_cents"] = usd_cents - withdrawable_cents
        if withdrawable_cents > usd_cents:
            out["alerts"].append("withdrawable exceeds usable balance: check the balance response")
    return out


def summary(con) -> dict:
    rows = con.execute("SELECT classification, COUNT(*) FROM asset_registry GROUP BY classification").fetchall()
    counts = {PERSONAL: 0, BOT_OWNED: 0, MANUALLY_AUTHORIZED: 0}
    counts.update({r[0]: r[1] for r in rows})
    b = con.execute("SELECT created_at, items, complete FROM baseline WHERE id=1").fetchone()
    return {"assets": counts, "baseline": dict(b) if b else None}
