"""Inventory protection: PERSONAL assets can never be traded by accident.

Pure local tests on a temporary SQLite file. No network, no keys.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from dmr import config, db, portfolio
from dmr.collect import authorize_cli, revoke_cli
from dmr.portfolio import BOT_OWNED, MANUALLY_AUTHORIZED, PERSONAL, PortfolioError, can_trade

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
AK = ("a-ak", "AK-47 | Redline (Field-Tested)")
AWP = ("a-awp", "AWP | Atheris (Field-Tested)")
ACTIONS = sorted(portfolio.TRADE_ACTIONS)


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "p.sqlite3")
    yield c
    c.close()


@pytest.fixture
def based(con):
    assert portfolio.create_baseline(con, None, [AK, AWP], complete=True, now=T0)
    return con


def cls(con, asset_id):
    return portfolio.get_asset(con, asset_id)["classification"]


# ---- baseline ----------------------------------------------------------------------------

def test_baseline_marks_everything_personal_and_is_frozen(based):
    assert {cls(based, a) for a, _ in (AK, AWP)} == {PERSONAL}
    assert portfolio.summary(based)["assets"] == {PERSONAL: 2, BOT_OWNED: 0, MANUALLY_AUTHORIZED: 0}
    assert portfolio.create_baseline(based, None, [("x", "y")], complete=True) is False
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("UPDATE baseline SET items=0")
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("DELETE FROM baseline")
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("INSERT INTO baseline(id, created_at, items, complete, sha256) VALUES (2,'x',0,1,'h')")


def test_baseline_rejects_conflicting_titles(con):
    with pytest.raises(PortfolioError):
        portfolio.create_baseline(con, None, [("a1", "X"), ("a1", "Y")], complete=True)
    assert not portfolio.has_baseline(con)


def test_unknown_assets_after_baseline_become_personal(based):
    r = portfolio.register_seen(based, [("new-1", "USP-S | Cortex (Field-Tested)"), AK])
    assert r == {"new_personal": 1, "title_mismatch": []}
    row = portfolio.get_asset(based, "new-1")
    assert row["classification"] == PERSONAL and row["origin"] == "discovered"


def test_title_change_is_reported_not_applied(based):
    r = portfolio.register_seen(based, [(AK[0], "Something Else")])
    assert r["title_mismatch"] == [AK[0]] and portfolio.get_asset(based, AK[0])["title"] == AK[1]


# ---- the guard ---------------------------------------------------------------------------

@pytest.mark.parametrize("action", ACTIONS)
def test_personal_never_tradable(based, action):
    d = can_trade(based, AK[0], AK[1], action, 10_000, now=T0)
    assert not d.allowed and "PERSONAL" in d.reason


@pytest.mark.parametrize("action", ACTIONS)
def test_unregistered_asset_never_tradable(based, action):
    assert not can_trade(based, "ghost", "Ghost", action, 100, now=T0).allowed


@pytest.mark.parametrize("bad", ["buy", "withdraw", "transfer", "", None, "SELL"])
def test_unknown_actions_denied(based, bad):
    portfolio.authorize(based, AK[0], AK[1], 500, 7, now=T0)
    assert not can_trade(based, AK[0], AK[1], bad, 1000, now=T0).allowed


def test_guard_fails_closed_on_broken_db(based):
    based.close()
    assert not can_trade(based, AK[0], AK[1], "sell", 1000, now=T0).allowed


# ---- manual authorization ----------------------------------------------------------------

def test_authorized_item_tradable_only_within_terms(based):
    portfolio.authorize(based, AK[0], AK[1], 500, 7, now=T0)
    assert cls(based, AK[0]) == MANUALLY_AUTHORIZED
    assert can_trade(based, AK[0], AK[1], "list", 500, now=T0).allowed
    assert can_trade(based, AK[0], AK[1], "delist", None, now=T0).allowed
    assert not can_trade(based, AK[0], AK[1], "list", 499, now=T0).allowed          # below minimum
    assert not can_trade(based, AK[0], AK[1], "sell", None, now=T0).allowed         # price required
    assert not can_trade(based, AK[0], AK[1], "reprice", True, now=T0).allowed      # bool is not a price
    assert not can_trade(based, AK[0], "Wrong title", "list", 900, now=T0).allowed  # title must match
    assert not can_trade(based, AK[0], AK[1], "list", 900, now=T0 + timedelta(days=7)).allowed  # expired
    assert not can_trade(based, AWP[0], AWP[1], "list", 900, now=T0).allowed        # other items untouched


def test_authorization_input_validation(based):
    with pytest.raises(PortfolioError):
        portfolio.authorize(based, AK[0], "Wrong", 500, 7, now=T0)
    with pytest.raises(PortfolioError):
        portfolio.authorize(based, AK[0], AK[1], 0, 7, now=T0)
    with pytest.raises(PortfolioError):
        portfolio.authorize(based, AK[0], AK[1], 500, config.AUTHORIZATION_MAX_DAYS + 1, now=T0)
    with pytest.raises(PortfolioError):
        portfolio.authorize(based, "ghost", "Ghost", 500, 7, now=T0)
    assert cls(based, AK[0]) == PERSONAL


def test_revoke_restores_protection(based):
    portfolio.authorize(based, AK[0], AK[1], 500, 7, now=T0)
    portfolio.revoke(based, AK[0], now=T0)
    assert cls(based, AK[0]) == PERSONAL
    assert not can_trade(based, AK[0], AK[1], "list", 900, now=T0).allowed


# ---- database triggers (second layer) ----------------------------------------------------

def test_trigger_blocks_direct_authorization_without_user_event(based):
    with pytest.raises(sqlite3.IntegrityError, match="user authorization event"):
        based.execute("UPDATE asset_registry SET classification='MANUALLY_AUTHORIZED', auth_min_price_cents=1, "
                      "auth_expires_at='2099-01-01T00:00:00+00:00' WHERE asset_id=?", (AK[0],))


def test_trigger_blocks_system_event_as_authorization(based):
    based.execute("INSERT INTO classification_events(asset_id, from_class, to_class, actor, reason, created_at) "
                  "VALUES (?, 'PERSONAL', 'MANUALLY_AUTHORIZED', 'system', 'x', 'now')", (AK[0],))
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("UPDATE asset_registry SET classification='MANUALLY_AUTHORIZED' WHERE asset_id=?", (AK[0],))


def test_trigger_blocks_personal_to_bot(based):
    with pytest.raises(sqlite3.IntegrityError, match="never become BOT_OWNED"):
        based.execute("UPDATE asset_registry SET classification='BOT_OWNED' WHERE asset_id=?", (AK[0],))


def test_trigger_blocks_delete_and_identity_change(based):
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("DELETE FROM asset_registry WHERE asset_id=?", (AK[0],))
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("UPDATE asset_registry SET title='X' WHERE asset_id=?", (AK[0],))
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("UPDATE asset_registry SET asset_id='X' WHERE asset_id=?", (AK[0],))


def test_trigger_blocks_lowering_authorized_minimum(based):
    portfolio.authorize(based, AK[0], AK[1], 500, 7, now=T0)
    with pytest.raises(sqlite3.IntegrityError, match="frozen"):
        based.execute("UPDATE asset_registry SET auth_min_price_cents=1 WHERE asset_id=?", (AK[0],))
    with pytest.raises(sqlite3.IntegrityError, match="frozen"):
        based.execute("UPDATE asset_registry SET auth_expires_at='2099-01-01' WHERE asset_id=?", (AK[0],))


def test_trigger_blocks_inserting_authorized_or_unbacked_bot_assets(based):
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("INSERT INTO asset_registry(asset_id,title,classification,origin,first_seen_at,updated_at) "
                      "VALUES ('n1','T','MANUALLY_AUTHORIZED','discovered','x','x')")
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("INSERT INTO asset_registry(asset_id,title,classification,origin,first_seen_at,updated_at) "
                      "VALUES ('n2','T','BOT_OWNED','bot_purchase','x','x')")


def test_events_are_append_only(based):
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("UPDATE classification_events SET to_class='BOT_OWNED'")
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("DELETE FROM classification_events")


# ---- bot-owned assets and capital ---------------------------------------------------------

def test_bot_purchase_cannot_claim_personal_asset(based):
    with pytest.raises((PortfolioError, sqlite3.IntegrityError)):
        portfolio.register_bot_purchase(based, AK[0], AK[1], "tx1", "of1", 300, now=T0)
    assert cls(based, AK[0]) == PERSONAL
    assert based.execute("SELECT COUNT(*) FROM bot_purchases").fetchone()[0] == 0
    assert portfolio.bot_cash_cents(based) == 969


def test_bot_owned_tradable_and_capital_tracked(based):
    portfolio.register_bot_purchase(based, "b1", "Revolution Case", "tx1", "of1", 300, now=T0)
    assert cls(based, "b1") == BOT_OWNED
    assert can_trade(based, "b1", "Revolution Case", "list", 350, now=T0).allowed
    assert not can_trade(based, "b1", "Other", "list", 350, now=T0).allowed
    assert portfolio.bot_cash_cents(based) == 669 and portfolio.open_exposure_cents(based) == 300
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("DELETE FROM bot_purchases")
    with pytest.raises(sqlite3.IntegrityError):
        based.execute("UPDATE capital_ledger SET amount_cents=0")


def test_exposure_and_capital_limits(based):
    assert config.OPERATING_CAPITAL_CENTS == 969 and config.MAX_REAL_EXPOSURE_CENTS == 969
    assert portfolio.can_spend(based, 969).allowed
    assert not portfolio.can_spend(based, 970).allowed
    assert not portfolio.can_spend(based, 0).allowed
    portfolio.register_bot_purchase(based, "b1", "Case", "tx1", "of1", 900, now=T0)
    assert not portfolio.can_spend(based, 70).allowed
    with pytest.raises(PortfolioError):
        portfolio.register_bot_purchase(based, "b2", "Case", "tx2", "of2", 70, now=T0)


def test_personal_proceeds_never_enter_bot_capital(based):
    portfolio.authorize(based, AK[0], AK[1], 500, 7, now=T0)
    with pytest.raises(sqlite3.IntegrityError, match="BOT_OWNED assets only"):
        based.execute("INSERT INTO capital_ledger(asset_id, kind, amount_cents, created_at) "
                      "VALUES (?, 'bot_sell', 900, 'x')", (AK[0],))
    assert portfolio.bot_cash_cents(based) == 969


def test_capital_report_four_separate_figures(based):
    # The user's real case: usd 9.69 usable, 1.90 withdrawable, bot capital 9.69.
    r = portfolio.capital_report(based, 969, 190)
    assert r["marketplace_usable_cents"] == 969
    assert r["withdrawable_cents"] == 190
    assert r["bot"]["operating_capital_cents"] == 969 and r["bot"]["cash_cents"] == 969
    assert r["personal"]["cash_cents"] == 0 and r["personal"]["skins_personal"] == 2
    assert r["usable_not_withdrawable_cents"] == 779 and r["usable_not_withdrawable_origin"] == "unverified"
    assert r["alerts"] == []  # 9.69 usable covers the 9.69 bot capital; withdrawable is irrelevant


def test_withdrawable_never_reduces_bot_capital_or_personal_cash(based):
    for w in (0, 190, 969):
        r = portfolio.capital_report(based, 969, w)
        assert r["bot"]["cash_cents"] == 969 and r["personal"]["cash_cents"] == 0 and r["alerts"] == []
    assert portfolio.can_spend(based, 969).allowed  # capital limit is not cut to the withdrawable amount


def test_capital_report_alerts(based):
    r = portfolio.capital_report(based, 2500, 2000)
    assert r["personal"]["cash_cents"] == 1531 and r["alerts"] == []
    assert portfolio.capital_report(based, 500, 100)["alerts"]   # usable below bot cash
    assert portfolio.capital_report(based, 969, 2000)["alerts"]  # inconsistent response
    r = portfolio.capital_report(based, None, None)
    assert r["personal"]["cash_cents"] is None and r["usable_not_withdrawable_cents"] is None


def test_paper_limits_unchanged():
    assert (config.PAPER_CAPITAL, config.MAX_PER_ITEM, config.MAX_EXPOSURE, config.MIN_CASH_RESERVE,
            config.DRAWDOWN_WARN_BPS, config.DRAWDOWN_STOP_BUYS_BPS) == (5000, 1000, 4000, 1000, 500, 1000)


# ---- interactive CLI ---------------------------------------------------------------------

def test_authorize_cli_requires_matching_code(tmp_path, capsys):
    dbp = tmp_path / "c.sqlite3"
    c = db.connect(dbp)
    portfolio.create_baseline(c, None, [AK], complete=True)
    c.close()
    with pytest.raises(PortfolioError, match="did not match"):
        authorize_cli(AK[0], "5.00", 7, dbp, ask=lambda m: "WRONG", make_code=lambda: "ABC123", require_tty=False)
    c = db.connect(dbp)
    assert cls(c, AK[0]) == PERSONAL
    c.close()
    authorize_cli(AK[0], "5.00", 7, dbp, ask=lambda m: "abc123", make_code=lambda: "ABC123", require_tty=False)
    c = db.connect(dbp)
    row = portfolio.get_asset(c, AK[0])
    assert row["classification"] == MANUALLY_AUTHORIZED and row["auth_min_price_cents"] == 500
    c.close()
    assert "stay PERSONAL" in capsys.readouterr().out
    revoke_cli(AK[0], dbp, require_tty=False)
    c = db.connect(dbp)
    assert cls(c, AK[0]) == PERSONAL


def test_assets_command_prints_non_ascii_titles(tmp_path, monkeypatch):
    import io
    import json as _json

    from dmr import collect as collect_mod
    dbp = tmp_path / "u.sqlite3"
    c = db.connect(dbp)
    portfolio.create_baseline(c, None, [("k1", "★ Karambit | Doppler (Factory New)")], complete=True)
    c.close()
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="cp1252")  # what a redirected Windows console uses
    monkeypatch.setattr("sys.stdout", out)
    original = collect_mod.assets_report
    monkeypatch.setattr(collect_mod, "assets_report", lambda: original(dbp))
    assert collect_mod.main(["assets"]) == 0
    out.flush()
    assert "★ Karambit" in _json.loads(raw.getvalue().decode("utf-8"))["items"][0]["title"]


def test_authorize_and_revoke_refuse_non_interactive(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit, match="interactively"):
        authorize_cli(AK[0], "5.00", 7, tmp_path / "x.sqlite3", ask=lambda m: "x")
    with pytest.raises(SystemExit, match="interactively"):
        revoke_cli(AK[0], tmp_path / "x.sqlite3")
