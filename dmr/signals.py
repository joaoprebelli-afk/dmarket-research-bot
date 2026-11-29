"""Opportunity analysis on stored snapshots. Writes RECORDS only; never places, prices or cancels anything.

Rule (signals-v1), per title in a market run:
  buy the cheapest DMarket offer -> sell instantly into the best buy order that matches that exact
  offer (float bucket, phase, paint seed) -> pay the seller fee for that price.
A row is a `signal` when the net edge is >= SIGNAL_MIN_NET_EDGE_CENTS, fees come from DMarket, and the
cost fits the bot capital/exposure limits; otherwise `rejected` with reasons. Every row carries the
warning that resale timing (trade lock after purchase) is not yet verified.
"""
import json
from datetime import datetime, timezone

from . import config
from .dmarket import Bid, Offer
from .fees import FeeBook, FeeSchedule, ReducedFee, net_edge
from .matching import best_bid_for
from .portfolio import can_spend

WARNINGS = ["resale_lock_unverified", "target_sale_fee_assumed_equal_to_listing_fee"]


def latest_fee_book(con) -> FeeBook | None:
    row = con.execute("SELECT MAX(run_id) FROM fee_schedules WHERE item_id IS NULL AND run_id IS NOT NULL").fetchone()
    if not row or row[0] is None:
        return None
    run_id = row[0]
    d = con.execute("SELECT fraction, min_amount_cents, source, verified FROM fee_schedules "
                    "WHERE run_id=? AND item_id IS NULL", (run_id,)).fetchone()
    default = FeeSchedule(d[0], d[1], d[2], bool(d[3]))
    reduced = tuple(
        ReducedFee(r[0], r[1], r[2], r[3], int(datetime.fromisoformat(r[4]).timestamp()))
        for r in con.execute("SELECT i.title, f.fraction, f.min_price_cents, f.max_price_cents, f.expires_at "
                             "FROM fee_schedules f JOIN items i ON i.id = f.item_id WHERE f.run_id=?", (run_id,)))
    return FeeBook(default, reduced)


def _offers(con, run_id: int, item_id: int, title: str) -> list[Offer]:
    return [Offer(r[0], title, r[1], r[2], r[3], r[4], r[5], r[6] or "", r[7], r[8], r[9])
            for r in con.execute("SELECT offer_id, offer_type, price_cents, float_value, float_part, paint_seed, "
                                 "phase, stickers, trade_lock_days, created_at FROM offers "
                                 "WHERE run_id=? AND item_id=? AND offer_type='dmarket'", (run_id, item_id))]


def _bids(con, run_id: int, item_id: int, title: str) -> list[Bid]:
    return [Bid(title, r[0], r[1], json.loads(r[2]))
            for r in con.execute("SELECT price_cents, amount, attrs_json FROM bids WHERE run_id=? AND item_id=?",
                                 (run_id, item_id))]


def evaluate(con, run_id: int, now: datetime | None = None) -> dict:
    """Analyze one market run and record one opportunity row per title that has a matching buy order."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    book = latest_fee_book(con)
    out = {"signals": 0, "rejected": 0, "no_matching_bid": 0, "no_offers": 0}
    items = con.execute("SELECT DISTINCT o.item_id, i.title FROM offers o JOIN items i ON i.id = o.item_id "
                        "WHERE o.run_id=?", (run_id,)).fetchall()
    for item_id, title in items:
        offers = _offers(con, run_id, item_id, title)
        if not offers:
            out["no_offers"] += 1
            continue
        cheapest = min(offers, key=lambda o: o.price_cents)
        hit = best_bid_for(cheapest, _bids(con, run_id, item_id, title))
        if hit is None:
            out["no_matching_bid"] += 1
            continue
        schedule = book.schedule_for(title, hit.price_cents, int(now.timestamp())) if book else config.DEFAULT_FEES
        edge = net_edge(cheapest.price_cents, hit.price_cents, schedule)
        reject = []
        if edge.net_cents < config.SIGNAL_MIN_NET_EDGE_CENTS:
            reject.append("net_edge_below_minimum")
        if not edge.fees_verified:
            reject.append("fees_not_read_from_dmarket")
        spend = can_spend(con, cheapest.price_cents)
        if not spend.allowed:
            reject.append(f"capital: {spend.reason}")
        verdict = "rejected" if reject else "signal"
        out["signals" if verdict == "signal" else "rejected"] += 1
        con.execute(
            "INSERT INTO opportunities(item_id, detected_at, buy_cents, exp_sell_cents, seller_fee_cents, "
            "slippage_cents, net_edge_cents, net_edge_bps, fees_verified, verdict, reasons_json, rules_version, run_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item_id, now.isoformat(timespec="seconds"), edge.buy_cents, edge.sell_cents, edge.seller_fee_cents,
             edge.slippage_cents, edge.net_cents, edge.net_bps, int(edge.fees_verified), verdict,
             json.dumps({"reject": reject, "warn": WARNINGS, "offer_id": cheapest.offer_id,
                         "bid_attrs": hit.attrs, "fee_fraction": schedule.fraction}, sort_keys=True),
             config.SIGNAL_RULES_VERSION, run_id))
    con.commit()
    return out
