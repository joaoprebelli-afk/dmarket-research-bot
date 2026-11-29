"""dmr-control MCP bridge: protocol, read-only data access, no secrets, no trading."""
import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from nacl.signing import SigningKey

from dmr import db, mcp_server, portfolio
from dmr.control import Paths, single_instance
from dmr.mcp_server import handle, serve

ROOT = Path(__file__).resolve().parent.parent
AK = "AK-47 | Redline (Field-Tested)"


@pytest.fixture
def paths(tmp_path):
    p = Paths(tmp_path)
    p.data.mkdir()
    con = db.connect(p.db)
    run = db.start_run(con, signed=True)
    iid = db.item_id(con, AK)
    con.execute("INSERT INTO balance_snapshots VALUES (?,?,?,?)", (run, 969, 190, db.now()))
    con.execute("INSERT INTO offers(run_id,item_id,offer_id,offer_type,price_cents,observed_at) VALUES (?,?,?,?,?,?)",
                (run, iid, "o1", "dmarket", 2457, db.now()))
    con.execute("INSERT INTO bids(run_id,item_id,price_cents,amount,attrs_json,observed_at) VALUES (?,?,?,?,?,?)",
                (run, iid, 2408, 1, "{}", db.now()))
    con.execute("INSERT INTO opportunities(item_id,detected_at,buy_cents,exp_sell_cents,seller_fee_cents,"
                "slippage_cents,net_edge_cents,net_edge_bps,fees_verified,verdict,reasons_json,rules_version,run_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (iid, db.now(), 2457, 2408, 241, 0, -290, -1180, 1, "rejected",
                 json.dumps({"reject": ["net_edge_below_minimum"], "warn": ["resale_lock_unverified"]}), "v1", run))
    con.execute("INSERT INTO api_log(ts, run_id, method, path, status, latency_ms) VALUES (?,?,?,?,?,?)",
                (db.now(), run, "GET", "/x", 429, 50))
    db.finish_run(con, run, "ok", 3, 1)
    portfolio.create_baseline(con, run, [("p1", AK)], complete=True)
    con.commit()
    con.close()
    p.log.parent.mkdir(parents=True)
    p.log.write_text("2026 INFO market: ok\n2026 INFO leaked " + "ab" * 32 + "\n", encoding="utf-8")
    (p.status).write_text(json.dumps({"pid": 1, "updated_at": db.now(), "steps": 5, "signals_total": 0,
                                      "last": {"market": {"at": "x", "status": "ok", "calls": 11}}}), encoding="utf-8")
    return p


def call(paths, name, args=None):
    r = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}},
               paths)
    res = r["result"]
    return res["isError"], (json.loads(res["content"][0]["text"]) if not res["isError"] else res["content"][0]["text"])


# ---- protocol -----------------------------------------------------------------------------------

def test_initialize_and_list_tools():
    r = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}})
    assert r["result"]["protocolVersion"] == "2025-06-18" and r["result"]["capabilities"]["tools"] is not None
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = [t["name"] for t in handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
    assert names == ["bot_status", "bot_start", "bot_stop", "latest_signals", "market_snapshot", "metrics", "tail_log"]


def test_unknown_protocol_version_gets_latest_supported():
    r = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
    assert r["result"]["protocolVersion"] == mcp_server.SUPPORTED_VERSIONS[0]


def test_errors():
    assert handle({"jsonrpc": "2.0", "id": 1, "method": "nope"})["error"]["code"] == -32601
    assert handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "buy"}})["error"]["code"] \
        == -32602
    assert handle({"id": 1})["error"]["code"] == -32600


def test_no_trading_tools_exist():
    names = {t["name"] for t in mcp_server.TOOLS}
    assert names == {"bot_status", "bot_start", "bot_stop", "latest_signals", "market_snapshot", "metrics",
                     "tail_log"}
    for n in names:
        for bad in ("buy", "sell", "list_item", "withdraw", "deposit", "offer", "target", "price_"):
            assert bad not in n


def test_serve_over_stdio_lines(paths):
    out = io.StringIO()
    serve(io.StringIO('{"jsonrpc":"2.0","id":1,"method":"ping"}\nnot json\n\n'
                      '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'), out, paths)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {}} and lines[1]["error"]["code"] == -32700
    assert len(lines) == 2


def test_real_subprocess_handshake():
    """Start the server exactly as OpenBot will (python -m dmr.mcp_server) and talk to it over stdio."""
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    p = subprocess.run([sys.executable, "-E", "-s", "-m", "dmr.mcp_server"], cwd=str(ROOT), capture_output=True,
                       input="\n".join(json.dumps(m) for m in msgs) + "\n", text=True, encoding="utf-8", timeout=30)
    resp = [json.loads(x) for x in p.stdout.splitlines()]
    assert [r["id"] for r in resp] == [1, 2] and len(resp[1]["result"]["tools"]) == 7


# ---- tools ---------------------------------------------------------------------------------------

def test_bot_status_reports_health_capital_and_assets(paths):
    err, s = call(paths, "bot_status")
    assert not err and s["trading"].startswith("disabled")
    assert s["health"]["state"] == "down" and s["bot"]["steps"] == 5
    c = s["capital"]
    assert (c["marketplace_usable_usd"], c["withdrawable_usd"], c["bot_operating_capital_usd"],
            c["personal_cash_usd"]) == ("9.69", "1.90", "9.69", "0.00")
    assert s["assets"]["assets"]["PERSONAL"] == 1
    with single_instance(paths.lock):
        assert call(paths, "bot_status")[1]["health"]["state"] == "running"


def test_latest_signals_market_snapshot_metrics(paths):
    err, s = call(paths, "latest_signals", {"limit": 5})
    assert not err and s["count"] == 1 and s["opportunities"][0]["net_usd"] == "-2.90"
    assert call(paths, "latest_signals", {"verdict": "signal"})[1]["count"] == 0
    err, m = call(paths, "market_snapshot", {"title": AK})
    t = m["titles"][0]
    assert (t["best_ask_usd"], t["best_buy_order_usd"]) == ("24.57", "24.08")
    err, x = call(paths, "metrics", {"hours": 24})
    assert x["api"]["rate_limited_429"] == 1 and x["opportunities"]["recorded"] == 1


@pytest.mark.parametrize("name,args", [("latest_signals", {"limit": 0}), ("latest_signals", {"limit": "5"}),
                                       ("latest_signals", {"verdict": "x"}), ("metrics", {"hours": 1000}),
                                       ("tail_log", {"lines": True}), ("market_snapshot", {"title": 5})])
def test_bad_arguments_are_tool_errors(paths, name, args):
    err, _ = call(paths, name, args)
    assert err


def test_tail_log_redacts_hex(paths):
    err, t = call(paths, "tail_log", {"lines": 5})
    assert not err and "[redacted-hex]" in t["lines"][1] and "ab" * 32 not in json.dumps(t)


def test_database_is_opened_read_only(paths):
    con = mcp_server._ro(paths)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        con.execute("DELETE FROM opportunities")
    con.close()
    before = paths.db.read_bytes()
    for name in ("bot_status", "latest_signals", "market_snapshot", "metrics"):
        call(paths, name)
    assert paths.db.read_bytes() == before  # no tool writes, no schema creation


def test_no_data_yet_is_reported_cleanly(tmp_path):
    p = Paths(tmp_path)
    err, msg = call(p, "latest_signals")
    assert err and "no data yet" in msg
    assert call(p, "bot_status")[1]["health"]["state"] == "never_started"


def test_start_and_stop_tools_delegate_to_control(paths, monkeypatch):
    seen = []
    monkeypatch.setattr("dmr.control.start_background", lambda p: seen.append("start") or {"started": True})
    monkeypatch.setattr("dmr.control.request_stop", lambda p: seen.append("stop") or {"stopped": True})
    assert call(paths, "bot_start")[1] == {"started": True}
    assert call(paths, "bot_stop")[1] == {"stopped": True}
    assert seen == ["start", "stop"]


def test_responses_never_contain_key_material(paths):
    sk = SigningKey.generate()
    secret = bytes(sk).hex() + sk.verify_key.encode().hex()
    paths.log.write_text(f"oops {secret}\n", encoding="utf-8")
    blob = "".join(json.dumps(call(paths, n)) for n in ("bot_status", "tail_log", "latest_signals", "metrics"))
    assert secret not in blob and secret[:64] not in blob
