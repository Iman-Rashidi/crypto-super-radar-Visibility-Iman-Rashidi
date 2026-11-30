---
title: Independent Radar — Crypto Discovery
emoji: 🛩️
colorFrom: blue
colorTo: slate
sdk: gradio
sdk_version: 5.9.1
app_file: app.py
pinned: false
---

# Independent Radar

A standalone, Persian-first cryptocurrency discovery and watchlist dashboard.

- Manual token search through public DexScreener search.
- Automatic discovery from the latest public token profiles.
- Live BTC, ETH, SOL, XRP and LINK market snapshot through CoinGecko.
- Separate local SQLite discovery and watchlist database.
- Optional Telegram alerts using dedicated Space secrets.
- No Render dependency, no shared operational database, no exchange API keys, no wallet integration, and no order execution.

## Telegram setup

In Hugging Face Space Settings → Variables and secrets, add:

- `INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN`
- `INDEPENDENT_RADAR_TELEGRAM_CHAT_ID`

The app does not read `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, Turso credentials, or exchange credentials. Use a dedicated bot and destination for this system.

## Data retention

SQLite is stored in the Space filesystem. On a free Space without persistent storage, local watchlist/discovery data may be lost after a rebuild or container replacement. Public data is fetched again during subsequent scans. A durable independent database can be added later without connecting to Render.

## Screening methodology

Ranking is a transparent heuristic using public liquidity, volume, pool age and 24-hour price change. It is not a security audit, price prediction, or buy recommendation. Newly created pools with missing age data are marked unverified; thin liquidity, low volume and extreme price movement are flagged.

The app is research-only and hard-coded to `NO_TRADE`. Bybit Demo/Testnet is reserved for a future, separately approved third stage and is not included in this release.
