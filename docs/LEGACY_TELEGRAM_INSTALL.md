# KAM Classic — Telegram-only install (/trade, /tradespot)

Branch `legacy/telegram-trade-classic`, based on tag `kam-classic-pre-unified`
(52384b8). Installs only the Telegram `/trade` and `/tradespot` surfaces.
Not installed: WebTrade, WebTrade2, WebBacktest, trademenu, `/backtest`,
`/fibolearn`, systemd units, web passwords, TradeCore/UniTrade.

## Install

```bash
cd /root/kam-legacy-telegram            # checkout of branch legacy/telegram-trade-classic
./install_telegram_legacy.sh --hermes-root /root/.hermes/hermes-agent --hermes-home /root/.hermes --dry-run
./install_telegram_legacy.sh --hermes-root /root/.hermes/hermes-agent --hermes-home /root/.hermes
hermes gateway restart                  # restart the gateway yourself to load the adapter + plugin
```

Options: `--skip-deps` (skip pip), `--allow-existing` (overwrite an existing
`plugins/trade`; backups are kept). The installer never starts, stops or
restarts a service.

## What it does

1. Preflight: `hermes_cli/`, the Telegram adapter, and `venv/bin/python` (>= 3.11) must exist.
2. Copies 65 Telegram-closure files into `<root>/plugins/trade/` (`installer/legacy_telegram_payload.txt`) and a stub `webtrade/__init__.py`. `webtrade/marketdata.py` is kept because `candles.py` uses it for exchange candles.
3. Patches the Telegram adapter with the `/trade` and `/tradespot` seams only (backup kept).
4. Enables the `trade` plugin and raises the Telegram menu cap to 61.
5. Writes `<home>/kam/install_state.json` with `capabilities: {trade: true}`.
6. Installs Python deps into the Hermes venv (unless `--skip-deps`) and imports the trade modules.

## Verification status

- Verified on a scratch tree (symlinked Hermes v0.21.3 source, pristine adapter): dry run, install, adapter compile, plugin registration = `['trade', 'tradespot']`, and all 28 agents import in the Hermes venv.
- Not verified: Hermes v1.0.0 adapter anchors (the target server was not available here), dependency install (`--skip-deps` only), and a live Telegram run.
