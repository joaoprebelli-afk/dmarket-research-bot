"""Snapshot collection (traditional DMarket Marketplace only, never P2P): fee schedule, aggregated
prices, offers, buy orders and recent sales for each title.

`collect` is unsigned. The only signed path is `collect-once`, which reads keys from a hidden
console prompt (never env vars, files or arguments) and runs under fixed hard limits.
"""
import hmac
import json
import secrets

from . import config, db, keystore, portfolio
from .account import (BALANCE_PATH, CLOSED_OFFERS_PATH, INVENTORY_PATH, USER_OFFERS_PATH, AccountClient,
                      AccountParseError, parse_balance, parse_closed_offers, parse_inventory, parse_user_offers)
from .dmarket import (AGGREGATED_PRICES_PATH, FEES_PATH, LAST_SALES_PATH, OFFERS_PATH, DMarketClient,
                      parse_aggregated, parse_offers, parse_sales, parse_targets, targets_path)
from .fees import FeeBook, FeeParseError, parse_fees
from .gateway import BudgetExceeded, Gateway, NetworkError
from .matching import best_bid_for, is_unrestricted
from .money import cents_from_dollars, fmt


class _Unauthorized(Exception):
    pass


def collect(titles, limit: int, db_path, *, signer=None, transport=None, endpoints=None,
            max_calls=None, deadline_s=None, max_retries=config.MAX_RETRIES) -> dict:
    wanted = config.COLLECT_ENDPOINTS if endpoints is None else frozenset(endpoints)
    titles = list(dict.fromkeys(titles))
    con = db.connect(db_path)
    run_id = db.start_run(con, signed=signer is not None)
    stats = {"run_id": run_id, "signed": signer is not None, "calls": 0, "errors": 0,
             "titles": {t: {} for t in titles}}

    def on_call(rec):
        stats["calls"] += 1
        if rec.status is None or rec.status >= 400:
            stats["errors"] += 1
        db.log_call(con, run_id, rec)

    status, note = "ok", None

    def fetch(endpoint: str, params: dict, call):
        """Send, store the raw body, and return parsed JSON, or None on a non-200 status."""
        nonlocal status
        resp = call()
        db.save_raw(con, run_id, endpoint, params, resp.status_code, resp.content)
        if resp.status_code in (401, 403):
            raise _Unauthorized(f"{resp.status_code} on {endpoint}: {resp.text[:200]} "
                                "(check the key pair and that the PC clock is within 2 minutes of real time)")
        if resp.status_code != 200:
            status = "partial"
            return None
        try:
            return resp.json()
        except ValueError:
            status = "partial"
            return None

    gw = Gateway(transport=transport, signer=signer, on_call=on_call, endpoints=endpoints,
                 max_calls=max_calls, deadline_s=deadline_s, max_retries=max_retries)
    signer = None  # the gateway holds the only reference from here on
    try:
        dm = DMarketClient(gw)

        if "fees" in wanted:
            stats["fees"] = _collect_fees(con, run_id, dm, fetch)
            if stats["fees"].get("error"):
                status = "partial"

        if "aggregated_prices" in wanted:
            for i in range(0, len(titles), 100):
                chunk = titles[i:i + 100]
                payload = fetch(AGGREGATED_PRICES_PATH, {"titles": chunk, "includeP2p": False},
                                lambda: dm.aggregated_prices(chunk))
                if payload is None:
                    continue
                rows = parse_aggregated(payload, chunk)
                db.insert_aggregated(con, run_id, rows, db.now())
                for r in rows:
                    stats["titles"][r.title]["agg_best_offer"] = fmt(r.offer_best_cents) if r.offer_best_cents else None
                    stats["titles"][r.title]["agg_best_order"] = fmt(r.order_best_cents) if r.order_best_cents else None
                con.commit()

        for title in titles:
            iid = db.item_id(con, title)
            t = stats["titles"][title]
            offers, bids = [], []
            if "offers" in wanted:
                payload = fetch(OFFERS_PATH, {"title": title, "limit": limit, "offerType": "dmarket"},
                                lambda: dm.offers(title, limit))
                if payload is not None:
                    offers, inexact, non_dm = parse_offers(payload, title)
                    db.insert_offers(con, run_id, iid, offers, db.now())
                    t.update(offers=len(offers), offers_dropped_inexact=inexact, offers_dropped_non_dmarket=non_dm,
                             best_ask=fmt(min(o.price_cents for o in offers)) if offers else None)
            if "targets" in wanted:
                payload = fetch(targets_path(title), {"title": title}, lambda: dm.targets(title))
                if payload is not None:
                    bids = parse_targets(payload, title)
                    db.insert_bids(con, run_id, iid, bids, db.now())
                    unrestricted = [b.price_cents for b in bids if is_unrestricted(b.attrs)]
                    t.update(bid_levels=len(bids),
                             best_bid=fmt(max(b.price_cents for b in bids)) if bids else None,
                             best_bid_any_attrs=fmt(max(unrestricted)) if unrestricted else None)
            if offers and bids:
                cheapest = min(offers, key=lambda o: o.price_cents)
                hit = best_bid_for(cheapest, bids)
                t["best_bid_matching_best_ask"] = fmt(hit.price_cents) if hit else None
            if "last_sales" in wanted:
                payload = fetch(LAST_SALES_PATH, {"title": title, "limit": min(limit, 20)},
                                lambda: dm.last_sales(title, min(limit, 20)))
                if payload is not None:
                    sales = parse_sales(payload, title)
                    t.update(sales=len(sales), new_sales=db.insert_sales(con, run_id, iid, sales),
                             last_sale=fmt(sales[0].price_cents) if sales else None)
            con.commit()
    except _Unauthorized as e:
        status, note = "unauthorized", str(e)
    except BudgetExceeded as e:
        status, note = "stopped_budget", str(e)
    except NetworkError as e:  # report type only: the exception carries request headers (F5)
        status, note = "failed", f"network error: {type(e).__name__}"
    finally:
        gw.close()
        con.commit()
        db.finish_run(con, run_id, status, stats["calls"], stats["errors"], note)
        con.close()
    stats["status"], stats["note"] = status, note
    return stats


def _collect_fees(con, run_id: int, dm: DMarketClient, fetch) -> dict:
    """Read every page of customized-fees (DMarket offers), parse and persist. Returns a summary."""
    default, reduced, skipped = None, [], 0
    for page in range(config.FEES_MAX_PAGES):
        offset = page * config.FEES_PAGE_SIZE
        payload = fetch(FEES_PATH, {"offset": offset, "limit": config.FEES_PAGE_SIZE, "offerType": "dmarket"},
                        lambda: dm.fees(config.FEES_PAGE_SIZE, offset))
        if payload is None:
            return {"error": "fees request failed"}
        try:
            book, bad = parse_fees(payload)
        except FeeParseError as e:
            return {"error": f"fees response invalid: {e}"}
        default = default or book.default
        reduced.extend(book.reduced)
        skipped += bad
        if len(payload.get("reducedFees") or []) < config.FEES_PAGE_SIZE:
            break
    book = FeeBook(default, tuple(reduced))
    db.insert_fees(con, run_id, book, db.now())
    con.commit()
    return {"default_fraction": book.default.fraction, "default_min_cents": book.default.min_amount_cents,
            "reduced": len(book.reduced), "reduced_skipped_invalid": skipped}


def run_once(prompt=None, transport=None, db_path=config.DB_PATH, require_tty=True) -> dict:
    """Single authenticated, read-only market collection under fixed limits:
    5 approved titles, offers/targets only, <=15 HTTP calls, <=120 s, no retries."""
    signer = keystore.prompt_signer(prompt, require_tty)
    return collect(config.ONCE_TITLES, config.ONCE_LIMIT, db_path, signer=signer, transport=transport,
                   endpoints=config.ONCE_ENDPOINTS, max_calls=config.ONCE_MAX_CALLS,
                   deadline_s=config.ONCE_DEADLINE_S, max_retries=0)


def collect_account(db_path, *, signer, transport=None) -> dict:
    """One read-only account snapshot (ACCOUNT_READ profile): balance, inventory, own listings, own closed
    sales. Creates the frozen PERSONAL baseline on the first complete read; later reads register unknown
    assets as PERSONAL. Hard limits: <=20 calls, <=120 s, no retries."""
    con = db.connect(db_path)
    run_id = db.start_run(con, signed=True)
    stats = {"run_id": run_id, "signed": True, "calls": 0, "errors": 0}

    def on_call(rec):
        stats["calls"] += 1
        if rec.status is None or rec.status >= 400:
            stats["errors"] += 1
        db.log_call(con, run_id, rec)

    status, note = "ok", None
    complete = {"inventory": False, "user_offers": False}

    def fetch(endpoint: str, params: dict, call):
        nonlocal status
        resp = call()
        db.save_raw(con, run_id, endpoint, params, resp.status_code, resp.content)
        if resp.status_code in (401, 403):
            raise _Unauthorized(f"{resp.status_code} on {endpoint}: {resp.text[:200]} "
                                "(check the key pair and that the PC clock is within 2 minutes of real time)")
        if resp.status_code != 200:
            status = "partial"
            return None
        try:
            return resp.json()
        except ValueError:
            status = "partial"
            return None

    def pages(name, path, max_pages, call, parse):
        out, cursor = [], ""
        for _ in range(max_pages):
            payload = fetch(path, {"cursor": cursor}, lambda: call(cursor))
            if payload is None:
                return out
            rows, cursor = parse(payload)
            out.extend(rows)
            if not cursor:
                complete[name] = True
                return out
        return out  # page cap reached: incomplete

    gw = Gateway(transport=transport, signer=signer, on_call=on_call, endpoints=config.ACCOUNT_READ_ENDPOINTS,
                 max_calls=config.ACCOUNT_MAX_CALLS, deadline_s=config.ACCOUNT_DEADLINE_S, max_retries=0)
    signer = None
    seen = []
    try:
        ac = AccountClient(gw)
        payload = fetch(BALANCE_PATH, {}, ac.balance)
        if payload is not None:
            bal = parse_balance(payload)
            db.insert_balance(con, run_id, bal, db.now())
            stats["balance"] = {"marketplace_usable": fmt(bal.usd_cents),
                                "withdrawable": fmt(bal.usd_withdrawable_cents)}
            stats["capital"] = portfolio.capital_report(con, bal.usd_cents, bal.usd_withdrawable_cents)
        inv = pages("inventory", INVENTORY_PATH, config.ACCOUNT_INVENTORY_MAX_PAGES, ac.inventory, parse_inventory)
        seen += [(i.asset_id, i.title) for i in inv]
        db.insert_inventory(con, run_id, inv, db.now())
        offers = pages("user_offers", USER_OFFERS_PATH, config.ACCOUNT_USER_OFFERS_MAX_PAGES, ac.user_offers,
                       parse_user_offers)
        seen += [(o.asset_id, o.title) for o in offers]
        db.insert_user_offers(con, run_id, offers, db.now())
        closed = pages("closed_offers", CLOSED_OFFERS_PATH, config.ACCOUNT_CLOSED_MAX_PAGES, ac.closed_offers,
                       parse_closed_offers)
        stats["closed_offers_new"] = db.insert_closed_offers(con, run_id, closed)
        stats.update(inventory_items=len(inv), own_listings=len(offers))
        con.commit()
    except _Unauthorized as e:
        status, note = "unauthorized", str(e)
    except BudgetExceeded as e:
        status, note = "stopped_budget", str(e)
    except NetworkError as e:
        status, note = "failed", f"network error: {type(e).__name__}"
    except (AccountParseError, KeyError, TypeError, ValueError) as e:
        status, note = "partial", f"parse error: {type(e).__name__}"
    finally:
        gw.close()
        stats.update(inventory_complete=complete["inventory"], listings_complete=complete["user_offers"])
        # Protection runs even on partial reads: everything seen is registered PERSONAL at minimum.
        try:
            full = complete["inventory"] and complete["user_offers"] and status == "ok"
            if not portfolio.has_baseline(con) and full:
                portfolio.create_baseline(con, run_id, seen, complete=True)
                stats["baseline"] = "created"
            else:
                stats["registered"] = portfolio.register_seen(con, seen)
                stats["baseline"] = "exists" if portfolio.has_baseline(con) else "pending (read incomplete)"
        except portfolio.PortfolioError as e:
            stats["registered"] = portfolio.register_seen(con, seen)
            status, note = "partial", f"baseline not created: {e}"
        stats["assets"] = portfolio.summary(con)["assets"]
        con.commit()
        db.finish_run(con, run_id, status, stats["calls"], stats["errors"], note)
        con.close()
    stats["status"], stats["note"] = status, note
    return stats


def run_account_once(prompt=None, transport=None, db_path=config.DB_PATH, require_tty=True) -> dict:
    signer = keystore.prompt_signer(prompt, require_tty)
    return collect_account(db_path, signer=signer, transport=transport)


def authorize_cli(asset_id: str, min_price: str, days: int, db_path=config.DB_PATH, ask=input,
                  make_code=lambda: secrets.token_hex(3).upper(), require_tty=True) -> str:
    """Interactive, per-item authorization of a PERSONAL asset for sale by the bot."""
    if require_tty:
        keystore.require_interactive("authorize")
    min_cents = cents_from_dollars(min_price)
    con = db.connect(db_path)
    try:
        row = portfolio.get_asset(con, asset_id)
        if row is None or row["classification"] != portfolio.PERSONAL:
            raise portfolio.PortfolioError("only a registered PERSONAL asset can be authorized")
        code = make_code()
        print(f"Asset: {asset_id}\nTitle: {row['title']}\nMinimum sale price: {fmt(min_cents)}\nValid for: {days} day(s)\n"
              "Proceeds from this sale stay PERSONAL and never enter the bot capital.")
        typed = ask(f"Type {code} to authorize the bot to sell THIS item: ").strip().upper()
        if not hmac.compare_digest(typed, code):
            raise portfolio.PortfolioError("confirmation code did not match; nothing changed")
        portfolio.authorize(con, asset_id, row["title"], min_cents, days)
        return f"{asset_id} is MANUALLY_AUTHORIZED"
    finally:
        con.close()


def revoke_cli(asset_id: str, db_path=config.DB_PATH, require_tty=True) -> str:
    if require_tty:
        keystore.require_interactive("revoke")
    con = db.connect(db_path)
    try:
        portfolio.revoke(con, asset_id)
        return f"{asset_id} is PERSONAL again"
    finally:
        con.close()


def assets_report(db_path=config.DB_PATH) -> dict:
    con = db.connect(db_path)
    try:
        rows = con.execute("SELECT asset_id, title, classification, origin, auth_min_price_cents, auth_expires_at "
                           "FROM asset_registry ORDER BY classification, title").fetchall()
        bal = con.execute("SELECT usd_cents, usd_withdrawable_cents FROM balance_snapshots "
                          "ORDER BY rowid DESC LIMIT 1").fetchone()
        return {**portfolio.summary(con),
                "capital": portfolio.capital_report(con, bal[0] if bal else None, bal[1] if bal else None),
                "items": [dict(r) for r in rows]}
    finally:
        con.close()


def main(argv=None) -> int:
    import argparse
    import sys

    if hasattr(sys.stdout, "reconfigure"):  # item titles contain non-cp1252 characters (e.g. ★ knives)
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    p = argparse.ArgumentParser(prog="dmr")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="collect one UNSIGNED market snapshot")
    c.add_argument("--titles", nargs="*", default=list(config.WATCHLIST))
    c.add_argument("--limit", type=int, default=20)
    c.add_argument("--db", default=str(config.DB_PATH))
    sub.add_parser("collect-once", help="one signed read-only market snapshot: 5 fixed skins, <=15 calls, <=120 s; "
                                        "keys are typed at a hidden prompt")
    sub.add_parser("account-once", help="one signed read-only ACCOUNT snapshot (balance, inventory, own listings, "
                                        "own closed sales): <=20 calls, <=120 s; keys typed at a hidden prompt")
    au = sub.add_parser("authorize", help="interactively authorize ONE personal item for sale by the bot")
    au.add_argument("asset_id")
    au.add_argument("--min-price", required=True, help="minimum sale price in USD, e.g. 4.50")
    au.add_argument("--days", type=int, default=7)
    rv = sub.add_parser("revoke", help="return a MANUALLY_AUTHORIZED item to PERSONAL")
    rv.add_argument("asset_id")
    sub.add_parser("assets", help="show asset classification and capital separation (local data only)")
    a = p.parse_args(argv)
    if a.cmd == "collect":
        if not 1 <= a.limit <= 100:
            p.error("--limit must be 1..100")
        stats = collect(a.titles, a.limit, a.db)
    elif a.cmd == "collect-once":
        stats = run_once()
    elif a.cmd == "account-once":
        stats = run_account_once()
    elif a.cmd in ("authorize", "revoke"):
        try:
            msg = (authorize_cli(a.asset_id, a.min_price, a.days) if a.cmd == "authorize" else revoke_cli(a.asset_id))
        except portfolio.PortfolioError as e:
            print(f"refused: {e}")
            return 2
        print(msg)
        return 0
    else:
        print(json.dumps(assets_report(), indent=2, ensure_ascii=False))
        return 0
    print(json.dumps(stats, indent=2, ensure_ascii=False))
    return 0 if stats["status"] == "ok" else 2
