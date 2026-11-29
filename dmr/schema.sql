-- All money columns are integer USD cents. All timestamps are ISO-8601 UTC.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  phase TEXT NOT NULL DEFAULT '',
  game_id TEXT NOT NULL DEFAULT 'a8db',
  UNIQUE (title, phase, game_id)
);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  signed INTEGER NOT NULL,
  calls INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'running',  -- running | ok | partial | unauthorized | failed
  note TEXT
);

CREATE TABLE IF NOT EXISTS raw_responses (
  id INTEGER PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES runs(id),
  endpoint TEXT NOT NULL,
  params_json TEXT NOT NULL,
  http_status INTEGER,
  fetched_at TEXT NOT NULL,
  body BLOB  -- zlib-compressed response body
);

CREATE TABLE IF NOT EXISTS offers (          -- asks (individual listings)
  run_id INTEGER NOT NULL REFERENCES runs(id),
  item_id INTEGER NOT NULL REFERENCES items(id),
  offer_id TEXT NOT NULL,
  offer_type TEXT NOT NULL CHECK (offer_type = 'dmarket'),  -- traditional marketplace only, never P2P
  price_cents INTEGER NOT NULL CHECK (price_cents > 0),
  float_value TEXT,
  float_part TEXT,                           -- normalized bucket, e.g. FT-2 (matches target floatPartValue)
  paint_seed INTEGER,
  phase TEXT,
  stickers INTEGER NOT NULL DEFAULT 0,
  trade_lock_days INTEGER,
  created_at TEXT,
  observed_at TEXT NOT NULL,
  PRIMARY KEY (run_id, offer_id)
);
CREATE INDEX IF NOT EXISTS ix_offers_item_time ON offers(item_id, observed_at);
CREATE INDEX IF NOT EXISTS ix_offers_offer ON offers(offer_id);

CREATE TABLE IF NOT EXISTS bids (            -- aggregated buy orders (targets)
  run_id INTEGER NOT NULL REFERENCES runs(id),
  item_id INTEGER NOT NULL REFERENCES items(id),
  price_cents INTEGER NOT NULL CHECK (price_cents > 0),
  amount INTEGER NOT NULL,
  attrs_json TEXT NOT NULL,
  observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_bids_item_time ON bids(item_id, observed_at);

CREATE TABLE IF NOT EXISTS sales (           -- executed trades only
  item_id INTEGER NOT NULL REFERENCES items(id),
  price_cents INTEGER NOT NULL CHECK (price_cents > 0),
  sold_at TEXT NOT NULL,
  tx_type TEXT,                              -- Offer (bought an ask) | Target (filled a buy order)
  float_value TEXT,
  paint_seed INTEGER,
  dedup_key TEXT NOT NULL UNIQUE,
  first_seen_run INTEGER REFERENCES runs(id)
);
CREATE INDEX IF NOT EXISTS ix_sales_item_time ON sales(item_id, sold_at);

-- Market-wide best prices per title, DMarket offers only (requested with includeP2p=false).
CREATE TABLE IF NOT EXISTS aggregated_prices (
  run_id INTEGER NOT NULL REFERENCES runs(id),
  item_id INTEGER NOT NULL REFERENCES items(id),
  offer_best_cents INTEGER CHECK (offer_best_cents IS NULL OR offer_best_cents > 0),
  offer_count INTEGER NOT NULL,
  order_best_cents INTEGER CHECK (order_best_cents IS NULL OR order_best_cents > 0),
  order_count INTEGER NOT NULL,
  include_p2p INTEGER NOT NULL CHECK (include_p2p = 0),
  observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_agg_item_time ON aggregated_prices(item_id, observed_at);

CREATE TABLE IF NOT EXISTS fee_schedules (
  run_id INTEGER REFERENCES runs(id),
  item_id INTEGER REFERENCES items(id),      -- NULL = default fee
  fraction TEXT NOT NULL,
  min_amount_cents INTEGER NOT NULL,
  min_price_cents INTEGER,
  max_price_cents INTEGER,
  expires_at TEXT,
  source TEXT NOT NULL,
  verified INTEGER NOT NULL,
  observed_at TEXT NOT NULL
);

-- ===================== REAL ACCOUNT (read-only snapshots) =====================
-- Never part of paper capital. No credentials are ever stored in any table.
CREATE TABLE IF NOT EXISTS inventory_snapshots (
  run_id INTEGER NOT NULL REFERENCES runs(id),
  asset_id TEXT NOT NULL,
  title TEXT NOT NULL,
  steam_asset_id TEXT,
  in_market INTEGER,
  tradable INTEGER,
  sale_restricted INTEGER,
  unlock_at TEXT,
  observed_at TEXT NOT NULL,
  PRIMARY KEY (run_id, asset_id)
);

CREATE TABLE IF NOT EXISTS user_offer_snapshots (   -- listings that exist on the account (any origin)
  run_id INTEGER NOT NULL REFERENCES runs(id),
  offer_id TEXT NOT NULL,
  asset_id TEXT NOT NULL,
  title TEXT NOT NULL,
  offer_type TEXT,
  price_cents INTEGER NOT NULL,
  observed_at TEXT NOT NULL,
  PRIMARY KEY (run_id, offer_id)
);

CREATE TABLE IF NOT EXISTS balance_snapshots (
  run_id INTEGER NOT NULL REFERENCES runs(id),
  usd_cents INTEGER NOT NULL,
  usd_withdrawable_cents INTEGER NOT NULL,
  observed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_closed_offers (  -- own closed sales; Fee = fee actually charged
  offer_id TEXT PRIMARY KEY,
  asset_id TEXT,
  title TEXT NOT NULL,
  price_cents INTEGER NOT NULL,
  fee_cents INTEGER,
  fee_percent TEXT,
  status TEXT,
  closed_at TEXT,
  first_seen_run INTEGER REFERENCES runs(id)
);

-- ===================== ASSET PROTECTION =====================
-- Classes: PERSONAL (protected, default), BOT_OWNED (bought by the bot, needs a bot_purchases record),
-- MANUALLY_AUTHORIZED (personal item the user explicitly authorized, needs a user_cli event).
CREATE TABLE IF NOT EXISTS baseline (
  id INTEGER PRIMARY KEY CHECK (id = 1),     -- exactly one baseline, ever
  run_id INTEGER REFERENCES runs(id),
  created_at TEXT NOT NULL,
  items INTEGER NOT NULL,
  complete INTEGER NOT NULL,
  sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_purchases (         -- written only by a future, separately approved executor
  asset_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  tx_id TEXT NOT NULL,
  offer_id TEXT NOT NULL,
  cost_cents INTEGER NOT NULL CHECK (cost_cents > 0),
  bought_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS asset_registry (
  asset_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  classification TEXT NOT NULL CHECK (classification IN ('PERSONAL', 'BOT_OWNED', 'MANUALLY_AUTHORIZED')),
  origin TEXT NOT NULL CHECK (origin IN ('baseline', 'discovered', 'bot_purchase')),
  first_seen_at TEXT NOT NULL,
  auth_min_price_cents INTEGER,
  auth_expires_at TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS classification_events (  -- append-only audit trail
  id INTEGER PRIMARY KEY,
  asset_id TEXT NOT NULL,
  from_class TEXT,
  to_class TEXT NOT NULL,
  actor TEXT NOT NULL CHECK (actor IN ('system', 'user_cli', 'bot')),
  reason TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capital_ledger (          -- bot capital movements; BOT_OWNED assets only
  id INTEGER PRIMARY KEY,
  asset_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('bot_buy', 'bot_sell', 'bot_fee')),
  amount_cents INTEGER NOT NULL,                     -- signed: buy/fee negative, sell positive
  created_at TEXT NOT NULL
);

-- Triggers: defense in depth below portfolio.can_trade().
CREATE TRIGGER IF NOT EXISTS registry_no_delete BEFORE DELETE ON asset_registry
BEGIN SELECT RAISE(ABORT, 'asset_registry rows cannot be deleted'); END;

CREATE TRIGGER IF NOT EXISTS registry_title_immutable BEFORE UPDATE OF title, asset_id ON asset_registry
WHEN NEW.title IS NOT OLD.title OR NEW.asset_id IS NOT OLD.asset_id
BEGIN SELECT RAISE(ABORT, 'asset identity is immutable'); END;

CREATE TRIGGER IF NOT EXISTS registry_never_becomes_bot BEFORE UPDATE OF classification ON asset_registry
WHEN NEW.classification = 'BOT_OWNED' AND OLD.classification <> 'BOT_OWNED'
BEGIN SELECT RAISE(ABORT, 'an existing asset can never become BOT_OWNED'); END;

CREATE TRIGGER IF NOT EXISTS registry_auth_needs_user_event BEFORE UPDATE OF classification ON asset_registry
WHEN NEW.classification = 'MANUALLY_AUTHORIZED' AND OLD.classification <> 'MANUALLY_AUTHORIZED'
 AND NOT EXISTS (SELECT 1 FROM classification_events e
                 WHERE e.id = (SELECT MAX(id) FROM classification_events WHERE asset_id = NEW.asset_id)
                   AND e.to_class = 'MANUALLY_AUTHORIZED' AND e.actor = 'user_cli' AND e.from_class = 'PERSONAL')
BEGIN SELECT RAISE(ABORT, 'MANUALLY_AUTHORIZED requires a user authorization event'); END;

CREATE TRIGGER IF NOT EXISTS registry_auth_only_from_personal BEFORE UPDATE OF classification ON asset_registry
WHEN NEW.classification = 'MANUALLY_AUTHORIZED' AND OLD.classification <> 'PERSONAL'
 AND OLD.classification <> 'MANUALLY_AUTHORIZED'
BEGIN SELECT RAISE(ABORT, 'only PERSONAL assets can be manually authorized'); END;

CREATE TRIGGER IF NOT EXISTS registry_auth_terms_frozen BEFORE UPDATE OF auth_min_price_cents, auth_expires_at ON asset_registry
WHEN OLD.classification = 'MANUALLY_AUTHORIZED' AND NEW.classification = 'MANUALLY_AUTHORIZED'
 AND (NEW.auth_min_price_cents IS NOT OLD.auth_min_price_cents OR NEW.auth_expires_at IS NOT OLD.auth_expires_at)
BEGIN SELECT RAISE(ABORT, 'authorization terms are frozen; revoke and authorize again'); END;

CREATE TRIGGER IF NOT EXISTS registry_insert_rules BEFORE INSERT ON asset_registry
WHEN NEW.classification = 'MANUALLY_AUTHORIZED'
  OR (NEW.classification = 'BOT_OWNED'
      AND NOT EXISTS (SELECT 1 FROM bot_purchases p WHERE p.asset_id = NEW.asset_id AND p.title = NEW.title))
  OR (NEW.classification = 'PERSONAL' AND NEW.origin = 'bot_purchase')
BEGIN SELECT RAISE(ABORT, 'new assets are PERSONAL unless backed by a bot purchase record'); END;

CREATE TRIGGER IF NOT EXISTS bot_purchase_cannot_claim_known_asset BEFORE INSERT ON bot_purchases
WHEN EXISTS (SELECT 1 FROM asset_registry WHERE asset_id = NEW.asset_id)
BEGIN SELECT RAISE(ABORT, 'asset already registered; a bot purchase cannot claim it'); END;

CREATE TRIGGER IF NOT EXISTS bot_purchases_no_update BEFORE UPDATE ON bot_purchases
BEGIN SELECT RAISE(ABORT, 'bot_purchases is append-only'); END;
CREATE TRIGGER IF NOT EXISTS bot_purchases_no_delete BEFORE DELETE ON bot_purchases
BEGIN SELECT RAISE(ABORT, 'bot_purchases is append-only'); END;

CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON classification_events
BEGIN SELECT RAISE(ABORT, 'classification_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON classification_events
BEGIN SELECT RAISE(ABORT, 'classification_events is append-only'); END;

CREATE TRIGGER IF NOT EXISTS baseline_no_update BEFORE UPDATE ON baseline
BEGIN SELECT RAISE(ABORT, 'baseline is frozen'); END;
CREATE TRIGGER IF NOT EXISTS baseline_no_delete BEFORE DELETE ON baseline
BEGIN SELECT RAISE(ABORT, 'baseline is frozen'); END;

CREATE TRIGGER IF NOT EXISTS ledger_bot_only BEFORE INSERT ON capital_ledger
WHEN NOT EXISTS (SELECT 1 FROM asset_registry WHERE asset_id = NEW.asset_id AND classification = 'BOT_OWNED')
BEGIN SELECT RAISE(ABORT, 'capital_ledger accepts BOT_OWNED assets only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON capital_ledger
BEGIN SELECT RAISE(ABORT, 'capital_ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON capital_ledger
BEGIN SELECT RAISE(ABORT, 'capital_ledger is append-only'); END;

CREATE TABLE IF NOT EXISTS opportunities (
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES items(id),
  detected_at TEXT NOT NULL,
  buy_cents INTEGER NOT NULL,
  exp_sell_cents INTEGER NOT NULL,
  seller_fee_cents INTEGER NOT NULL,
  slippage_cents INTEGER NOT NULL,
  net_edge_cents INTEGER NOT NULL,
  net_edge_bps INTEGER NOT NULL,
  fees_verified INTEGER NOT NULL,
  verdict TEXT NOT NULL,                     -- signal | rejected  (a signal is a record, never an order)
  reasons_json TEXT NOT NULL,
  rules_version TEXT NOT NULL,
  run_id INTEGER REFERENCES runs(id)
);

-- fill_class separates evidence quality:
--   confirmed_executable: instant fill against an observed, still-present ask / buy order
--   hypothetical: depends on our listing being chosen by a buyer (queue position modeled, not observed)
CREATE TABLE IF NOT EXISTS paper_trades (
  id INTEGER PRIMARY KEY,
  opportunity_id INTEGER REFERENCES opportunities(id),
  item_id INTEGER NOT NULL REFERENCES items(id),
  side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
  intended_cents INTEGER NOT NULL,
  filled_cents INTEGER,
  fee_cents INTEGER NOT NULL DEFAULT 0,
  fill_class TEXT CHECK (fill_class IN ('confirmed_executable', 'hypothetical')),
  fill_probability_bps INTEGER,
  status TEXT NOT NULL,                      -- pending | filled | expired | cancelled
  signal_at TEXT NOT NULL,
  filled_at TEXT,
  unlock_at TEXT,
  model_version TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_daily (
  day TEXT PRIMARY KEY,
  equity_cents INTEGER NOT NULL,
  cash_cents INTEGER NOT NULL,
  exposure_cents INTEGER NOT NULL,
  realized_confirmed_cents INTEGER NOT NULL,
  realized_hypothetical_cents INTEGER NOT NULL,
  unrealized_at_bid_cents INTEGER NOT NULL,
  drawdown_bps INTEGER NOT NULL,
  opps INTEGER NOT NULL,
  rejected INTEGER NOT NULL,
  fills INTEGER NOT NULL,
  avg_data_age_s INTEGER
);

CREATE TABLE IF NOT EXISTS api_log (         -- never stores headers, keys or query strings
  ts TEXT NOT NULL,
  run_id INTEGER,
  method TEXT NOT NULL,
  path TEXT NOT NULL,
  status INTEGER,
  latency_ms INTEGER,
  error TEXT
);
