"""dmr-control: a minimal MCP server (stdio, JSON-RPC 2.0, Python standard library only) for OpenBot.

Tools: bot_status, bot_start, bot_stop, latest_signals, market_snapshot, metrics, tail_log.

Guarantees (enforced by tests/test_static.py and tests/test_mcp_server.py):
- never imports keystore, gateway, collect, bot, dmarket or account: it cannot see keys or reach DMarket;
- opens SQLite only with `mode=ro` (read-only); never runs a collection cycle;
- no tool places, prices, lists or cancels anything; bot_start/bot_stop only start/stop the read-only bot;
- log lines are filtered for long hex strings before they are returned.

Run: .venv\\Scripts\\python.exe -E -s -m dmr.mcp_server   (OpenBot starts it; it speaks on stdin/stdout)
"""
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

from . import config, control, portfolio

SERVER_INFO = {"name": "dmr-control", "version": "1.0.0"}
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
HEX_RE = re.compile(r"\b[0-9a-fA-F]{40,}\b")

TOOLS = [
    {"name": "bot_status",
     "description": "Health of the DMarket read-only research bot: running/stopped/stalled, last tasks, failures, "
                    "signal count, asset classes and capital (marketplace-usable vs withdrawable kept separate). "
                    "Includes needs_restart for watchdogs. Never trades.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "bot_start",
     "description": "Start the read-only research bot detached from any terminal. Does nothing if it is already "
                    "running (single instance). The bot reads its own keys; this tool never sees them.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "bot_stop",
     "description": "Ask the bot to finish its current step and exit cleanly; marks the desired state as stopped so "
                    "the watchdog will not restart it. Never kills the process.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "latest_signals",
     "description": "Most recent recorded opportunities (verdict signal or rejected) with prices in cents and "
                    "reasons. Records only; nothing is ever executed.",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
         "verdict": {"type": "string", "enum": ["signal", "rejected", "any"], "default": "any"}},
         "additionalProperties": False}},
    {"name": "market_snapshot",
     "description": "Latest stored DMarket (non-P2P) market view per watchlist title: best ask, best buy order, "
                    "aggregated prices and counts, observation time. Reads stored data; makes no requests.",
     "inputSchema": {"type": "object", "properties": {"title": {"type": "string", "maxLength": 200}},
                     "additionalProperties": False}},
    {"name": "metrics",
     "description": "Counts over the last N hours: collection runs by status, API calls, errors, 429s, opportunities, "
                    "signals, average net edge.",
     "inputSchema": {"type": "object", "properties": {
         "hours": {"type": "integer", "minimum": 1, "maximum": 168, "default": 24}}, "additionalProperties": False}},
    {"name": "tail_log",
     "description": "Last lines of the bot log (data/logs/bot.log), with long hex strings redacted.",
     "inputSchema": {"type": "object", "properties": {
         "lines": {"type": "integer", "minimum": 1, "maximum": 200, "default": 40}}, "additionalProperties": False}},
]


class ToolError(ValueError):
    pass


def _ro(paths: control.Paths) -> sqlite3.Connection:
    if not paths.db.exists():
        raise ToolError("no data yet: the bot has not created its database")
    con = sqlite3.connect(f"file:{paths.db.as_posix()}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def _usd(cents):
    return None if cents is None else f"{cents / 100:.2f}"


def _int_arg(args: dict, name: str, default: int, lo: int, hi: int) -> int:
    v = args.get(name, default)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ToolError(f"{name} must be an integer between {lo} and {hi}")
    return v


def tool_bot_status(paths, args) -> dict:
    out = {"health": control.health(paths), "trading": "disabled (read-only research bot)"}
    st = control.read_status(paths)
    if st:
        out["bot"] = {k: st.get(k) for k in ("pid", "started_at", "updated_at", "steps", "consecutive_failures",
                                               "consecutive_auth_failures", "signals_total", "watchlist",
                                               "next_due_in_s")}
        out["last_tasks"] = {name: {k: v for k, v in t.items() if k in ("at", "status", "note", "calls", "analysis")}
                             for name, t in (st.get("last") or {}).items()}
    try:
        con = _ro(paths)
    except ToolError:
        return out
    try:
        bal = con.execute("SELECT usd_cents, usd_withdrawable_cents, observed_at FROM balance_snapshots "
                          "ORDER BY rowid DESC LIMIT 1").fetchone()
        cap = portfolio.capital_report(con, bal[0] if bal else None, bal[1] if bal else None)
        out["capital"] = {"marketplace_usable_usd": _usd(cap["marketplace_usable_cents"]),
                          "withdrawable_usd": _usd(cap["withdrawable_cents"]),
                          "bot_operating_capital_usd": _usd(cap["bot"]["operating_capital_cents"]),
                          "bot_cash_usd": _usd(cap["bot"]["cash_cents"]),
                          "bot_open_exposure_usd": _usd(cap["bot"]["open_exposure_cents"]),
                          "personal_cash_usd": _usd(cap["personal"]["cash_cents"]),
                          "balance_observed_at": bal[2] if bal else None, "alerts": cap["alerts"]}
        out["assets"] = portfolio.summary(con)
    finally:
        con.close()
    return out


def tool_bot_start(paths, args) -> dict:
    return control.start_background(paths)


def tool_bot_stop(paths, args) -> dict:
    return control.request_stop(paths)


def tool_latest_signals(paths, args) -> dict:
    limit = _int_arg(args, "limit", 10, 1, 50)
    verdict = args.get("verdict", "any")
    if verdict not in ("signal", "rejected", "any"):
        raise ToolError("verdict must be signal, rejected or any")
    con = _ro(paths)
    try:
        sql = ("SELECT o.detected_at, i.title, o.verdict, o.buy_cents, o.exp_sell_cents, o.seller_fee_cents, "
               "o.net_edge_cents, o.net_edge_bps, o.fees_verified, o.reasons_json FROM opportunities o "
               "JOIN items i ON i.id = o.item_id")
        params: list = []
        if verdict != "any":
            sql += " WHERE o.verdict = ?"
            params.append(verdict)
        rows = con.execute(sql + " ORDER BY o.id DESC LIMIT ?", (*params, limit)).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        reasons = json.loads(r["reasons_json"])
        out.append({"detected_at": r["detected_at"], "title": r["title"], "verdict": r["verdict"],
                    "buy_usd": _usd(r["buy_cents"]), "sell_to_buy_order_usd": _usd(r["exp_sell_cents"]),
                    "seller_fee_usd": _usd(r["seller_fee_cents"]), "net_usd": _usd(r["net_edge_cents"]),
                    "net_bps": r["net_edge_bps"], "fees_from_dmarket": bool(r["fees_verified"]),
                    "reject": reasons.get("reject", []), "warn": reasons.get("warn", [])})
    return {"count": len(out), "opportunities": out, "note": "records only; no order is ever placed"}


def tool_market_snapshot(paths, args) -> dict:
    title = args.get("title")
    if title is not None and (not isinstance(title, str) or len(title) > 200):
        raise ToolError("title must be a string")
    con = _ro(paths)
    try:
        titles = [title] if title else list(config.WATCHLIST)
        out = []
        for t in titles:
            item = con.execute("SELECT id FROM items WHERE title=? AND phase=''", (t,)).fetchone()
            if not item:
                out.append({"title": t, "data": None})
                continue
            iid = item[0]
            run = con.execute("SELECT MAX(run_id) FROM offers WHERE item_id=?", (iid,)).fetchone()[0]
            ask = con.execute("SELECT MIN(price_cents), COUNT(*), MAX(observed_at) FROM offers "
                              "WHERE item_id=? AND run_id=? AND offer_type='dmarket'", (iid, run)).fetchone()
            bid = con.execute("SELECT MAX(price_cents), COUNT(*) FROM bids WHERE item_id=? AND "
                              "run_id=(SELECT MAX(run_id) FROM bids WHERE item_id=?)", (iid, iid)).fetchone()
            agg = con.execute("SELECT offer_best_cents, offer_count, order_best_cents, order_count, observed_at "
                              "FROM aggregated_prices WHERE item_id=? ORDER BY rowid DESC LIMIT 1", (iid,)).fetchone()
            out.append({"title": t, "observed_at": ask[2], "best_ask_usd": _usd(ask[0]), "offers_seen": ask[1],
                        "best_buy_order_usd": _usd(bid[0]), "buy_order_levels": bid[1],
                        "aggregated": None if not agg else {
                            "best_offer_usd": _usd(agg[0]), "offer_count": agg[1], "best_order_usd": _usd(agg[2]),
                            "order_count": agg[3], "observed_at": agg[4], "include_p2p": False}})
    finally:
        con.close()
    return {"market": "DMarket traditional marketplace (P2P excluded)", "titles": out}


def tool_metrics(paths, args) -> dict:
    hours = _int_arg(args, "hours", 24, 1, 168)
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    con = _ro(paths)
    try:
        runs = {r[0]: r[1] for r in con.execute(
            "SELECT status, COUNT(*) FROM runs WHERE started_at >= ? GROUP BY status", (since,))}
        calls = con.execute("SELECT COUNT(*), SUM(status IS NULL OR status >= 400), SUM(status = 429) "
                            "FROM api_log WHERE ts >= ?", (since,)).fetchone()
        # median, not mean: one request stuck across a PC sleep can last hours and would distort an average
        median = con.execute("SELECT latency_ms FROM api_log WHERE ts >= ? AND latency_ms IS NOT NULL "
                             "ORDER BY latency_ms LIMIT 1 OFFSET (SELECT COUNT(*) FROM api_log WHERE ts >= ? "
                             "AND latency_ms IS NOT NULL) / 2", (since, since)).fetchone()
        slow = con.execute("SELECT COUNT(*) FROM api_log WHERE ts >= ? AND latency_ms >= 5000", (since,)).fetchone()
        opp = con.execute("SELECT COUNT(*), SUM(verdict='signal'), AVG(net_edge_cents), MAX(net_edge_cents) "
                          "FROM opportunities WHERE detected_at >= ?", (since,)).fetchone()
    finally:
        con.close()
    return {"window_hours": hours, "runs_by_status": runs,
            "api": {"calls": calls[0], "errors": calls[1] or 0, "rate_limited_429": calls[2] or 0,
                    "median_latency_ms": median[0] if median else None, "calls_over_5s": slow[0]},
            "opportunities": {"recorded": opp[0], "signals": opp[1] or 0,
                              "avg_net_usd": None if opp[2] is None else _usd(round(opp[2])),
                              "best_net_usd": _usd(opp[3])}}


def tool_tail_log(paths, args) -> dict:
    n = _int_arg(args, "lines", 40, 1, 200)
    if not paths.log.exists():
        return {"lines": [], "note": "no log yet"}
    with open(paths.log, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()[-n:]
    return {"lines": [HEX_RE.sub("[redacted-hex]", ln.rstrip("\n")) for ln in lines]}


HANDLERS = {"bot_status": tool_bot_status, "bot_start": tool_bot_start, "bot_stop": tool_bot_stop,
            "latest_signals": tool_latest_signals, "market_snapshot": tool_market_snapshot,
            "metrics": tool_metrics, "tail_log": tool_tail_log}
assert set(HANDLERS) == {t["name"] for t in TOOLS}


def _text(obj) -> str:
    return HEX_RE.sub("[redacted-hex]", json.dumps(obj, ensure_ascii=False, default=str))


def handle(msg: dict, paths: control.Paths = control.DEFAULT) -> dict | None:
    """Handle one JSON-RPC message. Returns the response, or None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "invalid request"}}
    method, mid, params = msg["method"], msg.get("id"), msg.get("params") or {}
    if "id" not in msg:  # notification (e.g. notifications/initialized): no response
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
        return ok({"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": SERVER_INFO,
                   "instructions": "Control and observe the read-only DMarket research bot. No trading tools exist."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in HANDLERS:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name!r}"}}
        if not isinstance(args, dict):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "arguments must be an object"}}
        try:
            result = HANDLERS[name](paths, args)
            return ok({"content": [{"type": "text", "text": _text(result)}], "isError": False})
        except ToolError as e:
            return ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
        except Exception as e:  # report the type only
            return ok({"content": [{"type": "text", "text": f"internal error: {type(e).__name__}"}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def serve(stdin=None, stdout=None, paths: control.Paths = control.DEFAULT) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            resp = handle(msg, paths)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stdin.reconfigure(encoding="utf-8")
    serve()
