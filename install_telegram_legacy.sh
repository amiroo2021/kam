#!/usr/bin/env bash
# Telegram-only KAM installer (legacy pre-TradeCore classic line).
#
# Installs Telegram /trade and /tradespot only. No WebTrade, WebTrade2,
# /backtest, /fibolearn, services or passwords.
#
# Usage:
#   ./install_telegram_legacy.sh --hermes-root /root/.hermes/hermes-agent --dry-run
#   ./install_telegram_legacy.sh --hermes-root /root/.hermes/hermes-agent
# Optional: --hermes-home PATH (default ~/.hermes), --skip-deps, --allow-existing
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"

root=""
prev=""
for arg in "$@"; do
  if [ "$prev" = "--hermes-root" ]; then root="$arg"; fi
  case "$arg" in --hermes-root=*) root="${arg#*=}" ;; esac
  prev="$arg"
done

if [ -z "$root" ]; then
  echo "ERROR: --hermes-root PATH is required (e.g. /root/.hermes/hermes-agent)" >&2
  exit 2
fi

# Use the Hermes venv so the installer runs with the gateway's own packages.
PY="$root/venv/bin/python"
if [ ! -x "$PY" ]; then
  echo "ERROR: $PY not found or not executable" >&2
  exit 1
fi

exec "$PY" "$REPO_DIR/installer/install_telegram_legacy.py" "$@"
