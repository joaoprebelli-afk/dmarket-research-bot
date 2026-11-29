"""Continuous, read-only research bot.

Start: `python bot.py` (foreground, Ctrl+C to stop) or `python bot.py --background` (detached, survives
closing the terminal / VS Code). Stop: `python bot.py --stop` or the OpenBot `bot_stop` tool, which
create data/bot.stop; the bot finishes its current step and exits cleanly.

Loop (one process, one SQLite file, no trading code anywhere):
  account  - on start only if the last good account read is older than BOT_ACCOUNT_REFRESH_S, then every
             BOT_ACCOUNT_REFRESH_S. New assets are registered PERSONAL; the baseline is never touched.
  fees     - on start, then every BOT_FEES_REFRESH_S; also prunes old raw response bodies.
  market   - every BOT_MARKET_INTERVAL_S: aggregated prices + DMarket offers + buy orders for the
             watchlist, then signals.evaluate() records opportunities.
Failures back off exponentially (capped); repeated 401/403 stop the bot; unexpected errors are logged
and retried, never fatal. A status file (data/bot_status.json) shows health without secrets.
"""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import config, control, db, keystore, signals
from .collect import collect, collect_account
from .control import BotAlreadyRunning, single_instance  # noqa: F401  (re-exported for callers/tests)

LOG = logging.getLogger("dmr.bot")
PATHS = control.DEFAULT
STATUS_PATH = PATHS.status
LOCK_PATH = PATHS.lock
LOG_PATH = PATHS.log
TASKS = ("account", "fees", "market")


class BotStopped(RuntimeError):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Bot:
    def __init__(self, signer, db_path=config.DB_PATH, transport=None, titles=config.WATCHLIST,
                 clock=time.monotonic, sleep=time.sleep, wallclock=_utcnow, status_path=STATUS_PATH):
        self._signer = signer
        self.db_path = db_path
        self.transport = transport
        self.titles = tuple(titles)
        self.clock, self.sleep, self.wallclock = clock, sleep, wallclock
        self.status_path = Path(status_path) if status_path else None
        self.failures = 0
        self.auth_failures = 0
        self.steps = 0
        self.signals_total = 0
        self.last: dict[str, dict] = {}
        self.started_at = wallclock().isoformat(timespec="seconds")
        now = clock()
        self.next_due = {"account": now if self.account_read_needed() else now + config.BOT_ACCOUNT_REFRESH_S,
                         "fees": now, "market": now}

    def __repr__(self) -> str:
        return f"Bot(titles={len(self.titles)})"

    # ---- scheduling ----------------------------------------------------------------------------

    def account_read_needed(self) -> bool:
        con = db.connect(self.db_path)
        try:
            from .portfolio import has_baseline
            if not has_baseline(con):
                return True
            row = con.execute("SELECT MAX(b.observed_at) FROM balance_snapshots b JOIN runs r ON r.id = b.run_id "
                              "WHERE r.status = 'ok'").fetchone()
        finally:
            con.close()
        if not row or not row[0]:
            return True
        age = self.wallclock() - datetime.fromisoformat(row[0])
        return age > timedelta(seconds=config.BOT_ACCOUNT_REFRESH_S)

    def backoff_s(self) -> float:
        return min(config.BOT_MARKET_INTERVAL_S * (2 ** max(self.failures - 1, 0)), config.BOT_MAX_BACKOFF_S)

    # ---- tasks ---------------------------------------------------------------------------------

    def task_account(self) -> dict:
        s = collect_account(self.db_path, signer=self._signer, transport=self.transport)
        return {"status": s["status"], "assets": s.get("assets"), "baseline": s.get("baseline"),
                "registered": s.get("registered"), "calls": s["calls"], "note": s.get("note")}

    def task_fees(self) -> dict:
        s = collect([], 1, self.db_path, signer=self._signer, transport=self.transport, endpoints={"fees"},
                    max_calls=config.FEES_MAX_PAGES + 1, deadline_s=config.BOT_MARKET_DEADLINE_S,
                    max_retries=config.BOT_MAX_RETRIES)
        con = db.connect(self.db_path)
        try:
            pruned = db.prune_raw(con, config.BOT_RAW_RETENTION_DAYS)
        finally:
            con.close()
        return {"status": s["status"], "fees": s.get("fees"), "raw_pruned": pruned, "calls": s["calls"],
                "note": s.get("note")}

    def task_market(self) -> dict:
        s = collect(self.titles, config.BOT_MARKET_LIMIT, self.db_path, signer=self._signer,
                    transport=self.transport, endpoints=config.BOT_MARKET_ENDPOINTS,
                    max_calls=config.BOT_MARKET_MAX_CALLS, deadline_s=config.BOT_MARKET_DEADLINE_S,
                    max_retries=config.BOT_MAX_RETRIES)
        result = {"status": s["status"], "calls": s["calls"], "errors": s["errors"], "note": s.get("note")}
        if s["status"] in ("ok", "partial"):
            con = db.connect(self.db_path)
            try:
                ev = signals.evaluate(con, s["run_id"], now=self.wallclock())
            finally:
                con.close()
            self.signals_total += ev["signals"]
            result["analysis"] = ev
        return result

    # ---- loop ----------------------------------------------------------------------------------

    def _record(self, name: str, result: dict) -> None:
        status = result.get("status", "error")
        self.last[name] = {"at": self.wallclock().isoformat(timespec="seconds"), **result}
        if status == "ok":
            self.failures = 0
            self.auth_failures = 0
        elif status == "unauthorized":
            self.failures += 1
            self.auth_failures += 1
        else:
            self.failures += 1
        level = logging.INFO if status == "ok" else logging.WARNING
        LOG.log(level, "%s: %s", name, json.dumps(result, ensure_ascii=False, default=str))
        if self.auth_failures >= config.BOT_MAX_AUTH_FAILURES:
            raise BotStopped(f"{self.auth_failures} consecutive authentication failures (401/403): the keys may be "
                             "revoked or the PC clock is off by more than 2 minutes. Fix it, then start the bot again.")

    def step(self) -> float:
        """Run every task that is due. Returns seconds until the next task is due."""
        intervals = {"account": config.BOT_ACCOUNT_REFRESH_S, "fees": config.BOT_FEES_REFRESH_S,
                     "market": config.BOT_MARKET_INTERVAL_S}
        for name in TASKS:
            if self.clock() < self.next_due[name]:
                continue
            try:
                result = getattr(self, f"task_{name}")()
            except (BotStopped, KeyboardInterrupt):
                raise
            except Exception as e:  # never crash the loop; log the type only (no payloads, no secrets)
                result = {"status": "error", "note": f"unexpected {type(e).__name__}"}
            self._record(name, result)
            ok = result.get("status") == "ok"
            self.next_due[name] = self.clock() + (intervals[name] if ok else self.backoff_s())
        self.steps += 1
        self.write_status()
        return max(0.0, min(self.next_due.values()) - self.clock())

    def run(self, max_steps: int | None = None, should_stop=lambda: False) -> str:
        """Loop until max_steps, a stop request, or an exception. Sleeps in <=1 s slices so a stop
        request is noticed quickly; a step that is running always finishes first."""
        while True:
            wait = self.step()
            if max_steps is not None and self.steps >= max_steps:
                return "max_steps"
            while True:
                if should_stop():
                    return "stop_requested"
                if wait <= 0:
                    break
                chunk = min(1.0, wait)
                self.sleep(chunk)
                wait -= chunk

    def status(self) -> dict:
        now = self.clock()
        return {"pid": os.getpid(), "started_at": self.started_at,
                "updated_at": self.wallclock().isoformat(timespec="seconds"), "steps": self.steps,
                "consecutive_failures": self.failures, "consecutive_auth_failures": self.auth_failures,
                "signals_total": self.signals_total, "watchlist": list(self.titles),
                "next_due_in_s": {k: max(0, round(v - now)) for k, v in self.next_due.items()},
                "last": self.last, "trading": "disabled (read-only research bot)"}

    def write_status(self, exit_info: dict | None = None) -> None:
        if not self.status_path:
            return
        data = self.status()
        if exit_info:
            data["exit"] = exit_info
        _write_json(self.status_path, data)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _exit(reason: str, detail: str = "") -> dict:
    return {"reason": reason, "detail": detail, "at": _utcnow().isoformat(timespec="seconds")}


def setup_logging(log_path: Path = LOG_PATH) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_h = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    console = logging.StreamHandler()
    for h in (file_h, console):
        h.setFormatter(fmt)
        LOG.addHandler(h)
    LOG.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx would log every URL at INFO


def main(argv=None) -> int:
    import argparse
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="bot.py", description="DMarket read-only research bot (no trading).")
    p.add_argument("--forget-keys", action="store_true", help="delete the saved DMarket keys and exit")
    p.add_argument("--status", action="store_true", help="print the last status file and exit")
    p.add_argument("--once", action="store_true", help="run one cycle of every task, then exit")
    p.add_argument("--background", action="store_true", help="start detached (survives closing the terminal)")
    p.add_argument("--stop", action="store_true", help="ask a running bot to finish its step and exit")
    a = p.parse_args(argv)
    if a.forget_keys:
        print("Saved keys deleted." if keystore.forget_keys() else "No saved keys found.")
        return 0
    if a.status:
        print(json.dumps({"health": control.health(PATHS), "status": control.read_status(PATHS)}, indent=2,
                         ensure_ascii=False))
        return 0
    if a.background:
        r = control.start_background(PATHS)
        print(json.dumps(r, indent=2, ensure_ascii=False))
        return 0 if r.get("started") or r.get("already_running") else 1
    if a.stop:
        r = control.request_stop(PATHS)
        print(json.dumps(r, indent=2, ensure_ascii=False))
        return 0 if r.get("stopped") else 1
    try:
        with single_instance(LOCK_PATH, attempts=10):
            return _run_locked(once=a.once)
    except BotAlreadyRunning as e:
        print(str(e))
        return 3


def _run_locked(once: bool) -> int:
    PATHS.stop.unlink(missing_ok=True)  # a stale stop request must not stop a fresh start
    setup_logging()
    try:
        signer = keystore.load_signer()
    except keystore.KeyEntryRefused as e:
        LOG.error("cannot start: %s", e)
        PATHS.disabled.write_text("missing_or_invalid_keys", encoding="utf-8")
        _write_json(STATUS_PATH, {"updated_at": _utcnow().isoformat(timespec="seconds"),
                                  "exit": _exit("missing_or_invalid_keys", str(e))})
        return 4
    bot = Bot(signer)
    del signer
    LOG.info("bot started (pid %s): watchlist=%d titles, market every %ss, trading disabled",
             os.getpid(), len(bot.titles), config.BOT_MARKET_INTERVAL_S)
    exit_info, code = None, 0
    try:
        reason = bot.run(max_steps=1 if once else None, should_stop=PATHS.stop.exists)
        exit_info = _exit("stopped_by_user", "bot_stop") if reason == "stop_requested" else _exit("once")
    except KeyboardInterrupt:
        PATHS.disabled.write_text("ctrl+c", encoding="utf-8")
        exit_info = _exit("stopped_by_user", "Ctrl+C")
    except BotStopped as e:
        PATHS.disabled.write_text("auth_failures", encoding="utf-8")
        exit_info, code = _exit("auth_failures", str(e)), 2
    except Exception as e:  # unexpected: record and let the watchdog restart it
        exit_info, code = _exit("crashed", type(e).__name__), 1
    finally:
        LOG.info("bot exiting: %s", (exit_info or {}).get("reason"))
        bot.write_status(exit_info)
        PATHS.stop.unlink(missing_ok=True)
    return code
