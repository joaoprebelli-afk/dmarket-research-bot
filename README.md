# DMarket market research bot (read-only) + MCP control server

**A Python bot that continuously reads the DMarket marketplace API (Ed25519-signed requests), records prices, fees and arbitrage signals in SQLite, and exposes its controls to AI agents through an MCP server.**

> Status: running locally as a personal research tool. **Read-only by design:** there is no buy, sell, listing, deposit or withdrawal code anywhere in the repo. Any future trading requires explicit human approval.

## What it does

- **Authenticated API client:** signs every request with Ed25519 (`method + path + body + timestamp`), as DMarket's API requires. Keys live only in memory and are never logged or printed.
- **Secure key storage:** on first run the keys are entered through a hidden prompt, validated, and saved in the OS credential manager (Windows Credential Manager). Nothing sensitive is stored in files or in the repo.
- **Continuous collection with schedules:** account and inventory every 6 h, fees every 6 h, market data (aggregated prices, offers, buy orders) every 2 minutes, followed by a signal pass that records opportunities.
- **Capital accounting with guardrails:** separates marketplace balance, withdrawable balance, a capped bot budget and personal assets, with invariants enforced by SQLite triggers (personal funds can never flow into the bot's capital).
- **Fee model** and price matching in integer cents.
- **Process control:** background mode, single-instance lock, clean stop file, health status file, and an hourly watchdog routine (in OpenBot) that restarts the bot only after a crash, never after a deliberate stop.

## MCP server: letting AI agents operate the bot

`dmr/mcp_server.py` is a stdio **MCP (Model Context Protocol) server**, written with the Python standard library only, that exposes 7 tools to any agent:

| Tool | What it does |
|---|---|
| `bot_status` | Health, last cycle, errors |
| `bot_start` / `bot_stop` | Start detached / request a clean stop |
| `latest_signals` | Most recent opportunities |
| `market_snapshot` | Current prices for tracked items |
| `metrics` | Collection and signal metrics |
| `tail_log` | Last lines of the bot log |

Security boundary: the MCP server opens SQLite **read-only**, never imports the key store, and never calls DMarket. Agents can observe and start/stop the bot, but can't reach credentials or the exchange.

## Quality

- **284 automated tests** (pytest): request signing, gateway, key store, account and capital accounting, fees and money math, collection, bot lifecycle, MCP server, plus static architecture tests that enforce the security boundaries: only the gateway module can touch the network, only the key store handles credentials, the MCP bridge can't reach keys or the network, secrets are never read from environment variables, and no trading or write code paths exist.

## Stack

Python 3 · httpx · PyNaCl (Ed25519) · SQLite (schema with triggers) · MCP (stdio) · pytest

## Run it

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\pip
python bot.py            # first run asks for the API keys (hidden prompt)
python bot.py --status   # health
python bot.py --once     # run a single cycle
python bot.py --background / --stop
python -m dmr assets     # local capital report, no network
python -m pytest         # tests
```

## How it was built

Specified and supervised by João Prebelli; implemented by AI agents orchestrated in OpenBot (Claude as the engineer), with tests written alongside every module.
