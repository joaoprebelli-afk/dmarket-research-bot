"""Continuous bot: scheduling, recovery, signals, and protection guarantees.

Fake clock + httpx.MockTransport; throwaway keys; no network, no real credentials.
"""
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from nacl.signing import SigningKey

from dmr import config, db, portfolio
from dmr.bot import Bot, BotAlreadyRunning, BotStopped, single_instance
from dmr.gateway import DMarketSigner

T0 = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
AK = "AK-47 | Redline (Field-Tested)"
TITLES = (AK,)


def inv_item(asset_id, title):
    return {"attributes": {"id": asset_id, "title": title, "tradable": True}, "inMarket": True}


class Market:
    """Configurable fake DMarket. Records every request."""

    def __init__(self, ask=900, bid=1200, fee="0.05", status=200):
        self.ask, self.bid, self.fee, self.status = ask, bid, fee, status
        self.inventory = [inv_item("p1", AK), inv_item("p2", "Revolution Case")]
        self.requests: list[httpx.Request] = []

    def __call__(self, r: httpx.Request):
        self.requests.append(r)
        if self.status != 200:
            return httpx.Response(self.status, json={"Code": "x"})
        p = r.url.path
        if p == "/account/v1/balance":
            return httpx.Response(200, json={"usd": "969", "usdAvailableToWithdraw": "190"})
        if p == "/marketplace-api/v2/user/inventory":
            return httpx.Response(200, json={"items": self.inventory, "cursor": ""})
        if p == "/marketplace-api/v2/user/offers":
            return httpx.Response(200, json={"items": [], "cursor": ""})
        if p == "/marketplace-api/v1/user-offers/closed":
            return httpx.Response(200, json={"Trades": [], "Cursor": ""})
        if p == "/exchange/v1/customized-fees":
            return httpx.Response(200, json={"defaultFee": {"fraction": self.fee, "minAmount": 1}, "reducedFees": []})
        if p == "/marketplace-api/v1/aggregated-prices":
            return httpx.Response(200, json={"aggregatedPrices": []})
        if p == "/marketplace-api/v2/offers":
            return httpx.Response(200, json={"items": [
                {"offerId": "d1", "priceCents": str(self.ask), "offerType": "dmarket",
                 "attributes": {"title": AK, "cs2": {"floatPart": "FLOAT_PART_FT_2"}}},
                {"offerId": "p2p1", "priceCents": "100", "offerType": "p2p", "attributes": {"title": AK, "cs2": {}}},
            ]})
        if p.startswith("/marketplace-api/v1/targets-by-title/"):
            return httpx.Response(200, json={"orders": [
                {"amount": "1", "price": str(self.bid), "title": AK, "attributes": {"floatPartValue": "any"}}]})
        return httpx.Response(404)

    def paths(self):
        return [r.url.path for r in self.requests]


class Clock:
    """Monotonic fake clock; the wall clock is anchored to real time because the DB stamps rows with it."""

    def __init__(self):
        self.t = 0.0
        self.base = datetime.now(timezone.utc)

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def wall(self):
        return self.base + timedelta(seconds=self.t)


def keypair():
    sk = SigningKey.generate()
    return sk.verify_key.encode().hex(), bytes(sk).hex()


@pytest.fixture
def env(tmp_path):
    pub, sec = keypair()
    market, clock = Market(), Clock()

    def make(**kw):
        return Bot(DMarketSigner(pub, sec), db_path=tmp_path / "bot.sqlite3", transport=httpx.MockTransport(market),
                   titles=TITLES, clock=clock, sleep=clock.sleep, wallclock=clock.wall,
                   status_path=tmp_path / "status.json", **kw)
    return {"make": make, "market": market, "clock": clock, "db": tmp_path / "bot.sqlite3",
            "status": tmp_path / "status.json", "keys": (pub, sec)}


def con_of(env):
    return db.connect(env["db"])


# ---- startup and scheduling -------------------------------------------------------------------

def test_first_step_runs_account_fees_market_and_records_signal(env):
    bot = env["make"]()
    bot.run(max_steps=1)
    assert {k: v["status"] for k, v in bot.last.items()} == {"account": "ok", "fees": "ok", "market": "ok"}
    assert bot.last["account"]["baseline"] == "created"
    c = con_of(env)
    row = c.execute("SELECT verdict, buy_cents, exp_sell_cents, seller_fee_cents, net_edge_cents, reasons_json "
                    "FROM opportunities").fetchone()
    # buy 900, sell into bid 1200, fee 5% = 60 -> net 240
    assert tuple(row[:5]) == ("signal", 900, 1200, 60, 240)
    assert "resale_lock_unverified" in json.loads(row[5])["warn"]
    assert bot.signals_total == 1


def test_market_repeats_every_interval_fees_and_account_do_not(env):
    bot = env["make"]()
    bot.run(max_steps=5)
    paths = env["market"].paths()
    assert paths.count("/marketplace-api/v1/aggregated-prices") == 5
    assert paths.count("/exchange/v1/customized-fees") == 1
    assert paths.count("/account/v1/balance") == 1
    assert env["clock"].t == pytest.approx(4 * config.BOT_MARKET_INTERVAL_S)


def test_account_read_not_repeated_on_restart_when_recent(env):
    env["make"]().run(max_steps=1)
    env["clock"].t += 3600  # restart one hour later
    bot = env["make"]()
    n = len(env["market"].requests)
    bot.run(max_steps=1)
    assert "/account/v1/balance" not in env["market"].paths()[n:]
    assert "account" not in bot.last


def test_account_and_fees_refresh_after_six_hours(env):
    bot = env["make"]()
    bot.run(max_steps=1)
    env["clock"].t += config.BOT_ACCOUNT_REFRESH_S
    bot.run(max_steps=bot.steps + 1)
    paths = env["market"].paths()
    assert paths.count("/account/v1/balance") == 2 and paths.count("/exchange/v1/customized-fees") == 2


# ---- protection guarantees --------------------------------------------------------------------

def test_existing_personal_baseline_is_never_modified(env):
    c = con_of(env)
    portfolio.create_baseline(c, None, [("p1", AK), ("p2", "Revolution Case")], complete=True, now=T0)
    before = c.execute("SELECT * FROM baseline").fetchall()
    c.close()
    env["market"].inventory.append(inv_item("new1", "USP-S | Cortex (Field-Tested)"))
    bot = env["make"]()
    bot.run(max_steps=3)
    c = con_of(env)
    assert c.execute("SELECT * FROM baseline").fetchall() == before
    assert {r[0] for r in c.execute("SELECT classification FROM asset_registry")} == {"PERSONAL"}
    assert portfolio.get_asset(c, "new1")["origin"] == "discovered"
    for a, t in (("p1", AK), ("p2", "Revolution Case"), ("new1", "USP-S | Cortex (Field-Tested)")):
        for action in portfolio.TRADE_ACTIONS:
            assert not portfolio.can_trade(c, a, t, action, 10**6).allowed


def test_bot_only_reads_never_writes(env):
    env["make"]().run(max_steps=6)
    for r in env["market"].requests:
        if r.method == "POST":
            assert r.url.path == "/marketplace-api/v1/aggregated-prices"
            assert json.loads(r.content)["filter"]["includeP2p"] is False
        else:
            assert r.method == "GET"
    assert not any("p2p" in p or "offers-buy" in p or "batch" in p for p in env["market"].paths())


def test_p2p_offers_never_stored_by_bot(env):
    env["make"]().run(max_steps=2)
    c = con_of(env)
    assert {r[0] for r in c.execute("SELECT offer_type FROM offers")} == {"dmarket"}
    assert not c.execute("SELECT 1 FROM offers WHERE offer_id='p2p1'").fetchone()


def test_capital_and_balances_untouched(env):
    env["make"]().run(max_steps=3)
    c = con_of(env)
    assert portfolio.bot_cash_cents(c) == 969 == config.OPERATING_CAPITAL_CENTS
    assert c.execute("SELECT COUNT(*) FROM capital_ledger").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM bot_purchases").fetchone()[0] == 0
    cap = portfolio.capital_report(c, 969, 190)
    assert cap["bot"]["cash_cents"] == 969 and cap["personal"]["cash_cents"] == 0


# ---- signals ----------------------------------------------------------------------------------

def test_signal_rejected_when_edge_negative(env):
    env["market"].ask, env["market"].bid = 1000, 1020  # 1020 - 51 fee - 1000 = -31
    env["make"]().run(max_steps=1)
    verdict, reasons = con_of(env).execute("SELECT verdict, reasons_json FROM opportunities").fetchone()
    assert verdict == "rejected" and "net_edge_below_minimum" in json.loads(reasons)["reject"]


def test_signal_rejected_when_cost_exceeds_bot_capital(env):
    env["market"].ask, env["market"].bid = 970, 1500
    env["make"]().run(max_steps=1)
    verdict, reasons = con_of(env).execute("SELECT verdict, reasons_json FROM opportunities").fetchone()
    assert verdict == "rejected" and any(r.startswith("capital:") for r in json.loads(reasons)["reject"])


def test_signal_rejected_without_dmarket_fees(env):
    bot = env["make"]()
    bot.next_due["fees"] = 1e12  # fees never read -> placeholder schedule
    bot.run(max_steps=1)
    reasons = json.loads(con_of(env).execute("SELECT reasons_json FROM opportunities").fetchone()[0])
    assert "fees_not_read_from_dmarket" in reasons["reject"]


# ---- errors, rate limits, recovery ------------------------------------------------------------

def test_backoff_grows_and_is_capped_then_recovers(env):
    bot = env["make"]()
    bot.run(max_steps=1)
    env["market"].status = 503
    waits = []
    for _ in range(6):
        env["clock"].t = bot.next_due["market"]
        bot.step()
        waits.append(bot.next_due["market"] - env["clock"].t)
    assert waits[:4] == [120, 240, 480, 900] and max(waits) == config.BOT_MAX_BACKOFF_S
    env["market"].status = 200
    env["clock"].t = bot.next_due["market"]
    bot.step()
    assert bot.failures == 0 and bot.next_due["market"] - env["clock"].t == config.BOT_MARKET_INTERVAL_S


def test_rate_limit_429_backs_off_without_crashing(env):
    env["market"].status = 429
    bot = env["make"]()
    bot.run(max_steps=1)
    assert bot.failures >= 1 and bot.auth_failures == 0


def test_stops_after_repeated_auth_failures(env):
    env["market"].status = 401
    bot = env["make"]()
    with pytest.raises(BotStopped, match="authentication"):
        bot.run(max_steps=10)
    assert bot.auth_failures == config.BOT_MAX_AUTH_FAILURES


def test_unexpected_error_is_logged_and_loop_continues(env, monkeypatch):
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        raise RuntimeError("secret-looking text must not be logged")
    monkeypatch.setattr("dmr.signals.evaluate", boom)
    bot = env["make"]()
    bot.run(max_steps=3)
    assert calls["n"] >= 2 and bot.last["market"]["status"] == "error"
    assert bot.last["market"]["note"] == "unexpected RuntimeError"


def test_ctrl_c_propagates_for_clean_shutdown(env):
    bot = env["make"]()

    def interrupt(s):
        raise KeyboardInterrupt
    bot.sleep = interrupt
    with pytest.raises(KeyboardInterrupt):
        bot.run()
    assert json.loads(env["status"].read_text(encoding="utf-8"))["steps"] == 1


# ---- monitoring and secrets ---------------------------------------------------------------------

def test_status_file_and_logs_contain_no_secrets(env, caplog):
    caplog.set_level(logging.INFO, logger="dmr.bot")
    bot = env["make"]()
    bot.run(max_steps=3)
    status = env["status"].read_text(encoding="utf-8")
    data = json.loads(status)
    assert data["trading"].startswith("disabled") and data["steps"] == 3
    assert set(data["next_due_in_s"]) == {"account", "fees", "market"}
    dump = "\n".join(sqlite3.connect(env["db"]).iterdump())
    for secret in env["keys"]:
        assert secret not in status and secret not in caplog.text and secret not in dump
    assert "redacted" not in repr(bot) and "DMarketSigner" not in repr(bot)


def test_single_instance_lock(tmp_path):
    lock = tmp_path / "bot.lock"
    with single_instance(lock):
        with pytest.raises(BotAlreadyRunning):
            with single_instance(lock):
                pass
    with single_instance(lock):  # released after exit
        pass


def test_raw_bodies_pruned_but_parsed_data_kept(env):
    bot = env["make"]()
    bot.run(max_steps=1)
    c = con_of(env)
    c.execute("UPDATE raw_responses SET fetched_at='2000-01-01T00:00:00+00:00'")
    c.commit()
    offers_before = c.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
    c.close()
    env["clock"].t += config.BOT_FEES_REFRESH_S
    bot.run(max_steps=bot.steps + 1)
    c = con_of(env)
    assert bot.last["fees"]["raw_pruned"] > 0
    assert c.execute("SELECT COUNT(*) FROM offers").fetchone()[0] >= offers_before
