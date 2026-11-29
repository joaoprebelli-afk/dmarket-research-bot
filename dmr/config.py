"""Experiment configuration. Contains NO secrets."""
from pathlib import Path

from .fees import FeeSchedule

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "dmr.sqlite3"

GAME_ID_CS2 = "a8db"

# Paper capital (cents). Real inventory is tracked in a separate table and never counted here.
PAPER_CAPITAL = 5_000
MAX_PER_ITEM = 1_000
MAX_EXPOSURE = 4_000
MIN_CASH_RESERVE = 1_000
DRAWDOWN_WARN_BPS = 500
DRAWDOWN_STOP_BUYS_BPS = 1_000

# Gateway
MAX_RPS = 2.0
MAX_RETRIES = 3
TIMEOUT_S = 20.0

# PLACEHOLDER until /exchange/v1/customized-fees is read. Deliberately conservative; unverified.
DEFAULT_FEES = FeeSchedule(fraction="0.10", min_amount_cents=1, source="placeholder-unverified", verified=False)

# Day-1 calibration watchlist, approved by the user. Prices/liquidity are NOT yet verified;
# items above the $10 per-item cap stay as calibration references only.
WATCHLIST = (
    "AK-47 | Redline (Field-Tested)",
    "AWP | Atheris (Field-Tested)",
    "M4A1-S | Decimator (Field-Tested)",
    "Glock-18 | Water Elemental (Field-Tested)",
    "USP-S | Cortex (Field-Tested)",
)

# Real-account operating capital (cents), decided by the user. A CAPITAL LIMIT, not an authorization to
# trade: no trading endpoint exists in this project. Independent of the paper limits above.
# Proceeds from MANUALLY_AUTHORIZED (personal) items never enter this capital.
# It is measured against the Marketplace-usable balance (DMarket `usd`), NOT against the withdrawable
# balance (`usdAvailableToWithdraw`); the withdrawable amount is never subtracted. See README.md.
OPERATING_CAPITAL_CENTS = 969
MAX_REAL_EXPOSURE_CENTS = 969

# Gateway endpoint profiles. A Gateway created without `endpoints` gets MARKET_ENDPOINTS only;
# account reads require passing ACCOUNT_READ_ENDPOINTS explicitly.
MARKET_ENDPOINTS = frozenset({"offers", "targets", "last_sales", "fees", "aggregated_prices"})
ACCOUNT_READ_ENDPOINTS = frozenset({"inventory", "user_offers", "balance", "closed_offers"})

# Endpoints used by the plain `collect` command. last-sales is excluded (user decision 2026-10-30): the API
# gives no way to separate P2P from traditional-marketplace sales, so it is not used for liquidity.
COLLECT_ENDPOINTS = frozenset({"fees", "aggregated_prices", "offers", "targets"})
FEES_PAGE_SIZE = 100
FEES_MAX_PAGES = 5

# Hard limits for the single authenticated run (`python -m dmr collect-once`). Not overridable from the CLI.
ONCE_TITLES = WATCHLIST
ONCE_ENDPOINTS = frozenset({"offers", "targets"})
ONCE_MAX_CALLS = 15
ONCE_DEADLINE_S = 120.0
ONCE_LIMIT = 5

# Hard limits for the single authenticated ACCOUNT read (`python -m dmr account-once`).
ACCOUNT_PAGE_SIZE = 100
ACCOUNT_INVENTORY_MAX_PAGES = 10
ACCOUNT_USER_OFFERS_MAX_PAGES = 5
ACCOUNT_CLOSED_MAX_PAGES = 3
ACCOUNT_MAX_CALLS = 20
ACCOUNT_DEADLINE_S = 120.0

# MANUALLY_AUTHORIZED grants expire; the longest allowed validity.
AUTHORIZATION_MAX_DAYS = 30

# ---- Continuous bot (`python bot.py`): read-only collection + signal logging, no trading ----
CREDENTIAL_TARGET = "dmr-research/dmarket"      # Windows Credential Manager entry (generic credential)
BOT_MARKET_INTERVAL_S = 120                     # market snapshot cadence
BOT_FEES_REFRESH_S = 6 * 3600                   # customized-fees list changes daily
BOT_ACCOUNT_REFRESH_S = 6 * 3600                # account/inventory re-read (detects new PERSONAL items)
BOT_MARKET_ENDPOINTS = frozenset({"aggregated_prices", "offers", "targets"})  # no last-sales, no P2P
BOT_MARKET_LIMIT = 20                           # offers per title per snapshot
BOT_MARKET_MAX_CALLS = 30                       # hard cap per market cycle (1 + 2 per title, with 1 retry)
BOT_MARKET_DEADLINE_S = 90.0
BOT_MAX_RETRIES = 1
BOT_MAX_BACKOFF_S = 900                         # longest wait after repeated failures
BOT_MAX_AUTH_FAILURES = 3                       # consecutive 401/403 cycles before the bot stops itself
BOT_RAW_RETENTION_DAYS = 3                      # raw response bodies older than this are pruned
SIGNAL_RULES_VERSION = "signals-v1"
SIGNAL_MIN_NET_EDGE_CENTS = 1
