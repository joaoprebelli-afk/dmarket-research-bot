"""SQLite access. Parameterized queries only."""
import json
import sqlite3
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA.read_text(encoding="utf-8"))
    _migrate(con)
    return con


# Columns added after the first schema version; older DB files get them via ALTER TABLE.
_ADDED_COLUMNS = (("offers", "float_part", "TEXT"), ("fee_schedules", "run_id", "INTEGER"),
                  ("opportunities", "run_id", "INTEGER"))


def prune_raw(con: sqlite3.Connection, older_than_days: int) -> int:
    """Delete raw response bodies (our own cache) older than N days. Parsed tables are kept."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat(timespec="seconds")
    cur = con.execute("DELETE FROM raw_responses WHERE fetched_at < ?", (cutoff,))
    con.commit()
    return cur.rowcount


def _migrate(con: sqlite3.Connection) -> None:
    for table, column, decl in _ADDED_COLUMNS:
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    con.commit()


def item_id(con: sqlite3.Connection, title: str, phase: str = "", game_id: str = "a8db") -> int:
    con.execute("INSERT OR IGNORE INTO items(title, phase, game_id) VALUES (?,?,?)", (title, phase, game_id))
    return con.execute("SELECT id FROM items WHERE title=? AND phase=? AND game_id=?", (title, phase, game_id)).fetchone()[0]


def start_run(con, signed: bool) -> int:
    cur = con.execute("INSERT INTO runs(started_at, signed) VALUES (?,?)", (now(), int(signed)))
    con.commit()
    return cur.lastrowid


def finish_run(con, run_id: int, status: str, calls: int, errors: int, note: str | None = None) -> None:
    con.execute("UPDATE runs SET finished_at=?, status=?, calls=?, errors=?, note=? WHERE id=?",
                (now(), status, calls, errors, note, run_id))
    con.commit()


def save_raw(con, run_id: int, endpoint: str, params: dict, status: int | None, body: bytes) -> None:
    con.execute("INSERT INTO raw_responses(run_id, endpoint, params_json, http_status, fetched_at, body) VALUES (?,?,?,?,?,?)",
                (run_id, endpoint, json.dumps(params, sort_keys=True), status, now(), zlib.compress(body)))


def log_call(con, run_id: int | None, rec) -> None:
    con.execute("INSERT INTO api_log(ts, run_id, method, path, status, latency_ms, error) VALUES (?,?,?,?,?,?,?)",
                (datetime.fromtimestamp(rec.ts, timezone.utc).isoformat(timespec="seconds"),
                 run_id, rec.method, rec.path, rec.status, rec.latency_ms, rec.error))


def insert_offers(con, run_id: int, iid: int, offers, observed_at: str) -> None:
    if any(o.offer_type != "dmarket" for o in offers):  # also enforced by a CHECK on new DB files
        raise ValueError("only traditional DMarket offers may be stored (P2P is out of scope)")
    con.executemany(
        "INSERT OR IGNORE INTO offers(run_id,item_id,offer_id,offer_type,price_cents,float_value,float_part,paint_seed,"
        "phase,stickers,trade_lock_days,created_at,observed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(run_id, iid, o.offer_id, o.offer_type, o.price_cents, o.float_value, o.float_part, o.paint_seed, o.phase,
          o.stickers, o.trade_lock_days, o.created_at, observed_at) for o in offers])


def _b(v):
    return None if v is None else int(bool(v))


def insert_balance(con, run_id: int, bal, observed_at: str) -> None:
    con.execute("INSERT INTO balance_snapshots(run_id, usd_cents, usd_withdrawable_cents, observed_at) VALUES (?,?,?,?)",
                (run_id, bal.usd_cents, bal.usd_withdrawable_cents, observed_at))


def insert_inventory(con, run_id: int, items, observed_at: str) -> None:
    con.executemany(
        "INSERT OR IGNORE INTO inventory_snapshots(run_id, asset_id, title, steam_asset_id, in_market, tradable, "
        "sale_restricted, unlock_at, observed_at) VALUES (?,?,?,?,?,?,?,?,?)",
        [(run_id, i.asset_id, i.title, i.steam_asset_id, _b(i.in_market), _b(i.tradable), _b(i.sale_restricted),
          i.unlock_at, observed_at) for i in items])


def insert_user_offers(con, run_id: int, offers, observed_at: str) -> None:
    con.executemany(
        "INSERT OR IGNORE INTO user_offer_snapshots(run_id, offer_id, asset_id, title, offer_type, price_cents, "
        "observed_at) VALUES (?,?,?,?,?,?,?)",
        [(run_id, o.offer_id, o.asset_id, o.title, o.offer_type, o.price_cents, observed_at) for o in offers])


def insert_closed_offers(con, run_id: int, closed) -> int:
    before = con.total_changes
    con.executemany(
        "INSERT OR IGNORE INTO account_closed_offers(offer_id, asset_id, title, price_cents, fee_cents, fee_percent, "
        "status, closed_at, first_seen_run) VALUES (?,?,?,?,?,?,?,?,?)",
        [(c.offer_id, c.asset_id, c.title, c.price_cents, c.fee_cents, c.fee_percent, c.status, c.closed_at, run_id)
         for c in closed])
    return con.total_changes - before


def insert_aggregated(con, run_id: int, rows, observed_at: str) -> None:
    con.executemany(
        "INSERT INTO aggregated_prices(run_id,item_id,offer_best_cents,offer_count,order_best_cents,order_count,"
        "include_p2p,observed_at) VALUES (?,?,?,?,?,?,0,?)",
        [(run_id, item_id(con, r.title), r.offer_best_cents, r.offer_count, r.order_best_cents, r.order_count,
          observed_at) for r in rows])


def insert_fees(con, run_id: int, book, observed_at: str) -> None:
    d = book.default
    rows = [(run_id, None, d.fraction, d.min_amount_cents, None, None, None, d.source, int(d.verified), observed_at)]
    for r in book.reduced:
        rows.append((run_id, item_id(con, r.title), r.fraction, d.min_amount_cents, r.min_price_cents,
                     r.max_price_cents, datetime.fromtimestamp(r.expires_at, timezone.utc).isoformat(timespec="seconds"),
                     f"{d.source}:reduced", int(d.verified), observed_at))
    con.executemany(
        "INSERT INTO fee_schedules(run_id,item_id,fraction,min_amount_cents,min_price_cents,max_price_cents,expires_at,"
        "source,verified,observed_at) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)


def insert_bids(con, run_id: int, iid: int, bids, observed_at: str) -> None:
    con.executemany(
        "INSERT INTO bids(run_id,item_id,price_cents,amount,attrs_json,observed_at) VALUES (?,?,?,?,?,?)",
        [(run_id, iid, b.price_cents, b.amount, json.dumps(b.attrs, sort_keys=True), observed_at) for b in bids])


def insert_sales(con, run_id: int, iid: int, sales) -> int:
    before = con.total_changes
    con.executemany(
        "INSERT OR IGNORE INTO sales(item_id,price_cents,sold_at,tx_type,float_value,paint_seed,dedup_key,first_seen_run)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [(iid, s.price_cents, s.sold_at, s.tx_type, s.float_value, s.paint_seed, s.dedup_key, run_id) for s in sales])
    return con.total_changes - before
