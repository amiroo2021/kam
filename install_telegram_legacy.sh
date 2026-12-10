#!/usr/bin/env bash
# Telegram-only KAM installer (legacy pre-TradeCore classic line).
#
# Installs Telegram /trade and /tradespot only. No WebTrade, WebTrade2,
# /backtest, /fibolearn, services or passwords.
#
# Usage:
#   ./install_telegram_legacy.sh --hermes-root /root/.hermes/hermes-agent --dry-run
#   ./install_telegram_legacy.sh --hermes-root /root/.hermes/hermes-agent
# Override: HERMES_PYTHON=/absolute/path/to/the/Hermes/environment/bin/python
# Optional: --hermes-home PATH, --skip-deps, --allow-existing
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"

root=""
home="${HERMES_HOME:-$HOME/.hermes}"
prev=""
for arg in "$@"; do
  if [ "$prev" = "--hermes-root" ]; then root="$arg"; fi
  if [ "$prev" = "--hermes-home" ]; then home="$arg"; fi
  case "$arg" in --hermes-root=*) root="${arg#*=}" ;; --hermes-home=*) home="${arg#*=}" ;; esac
  prev="$arg"
done

if [ -z "$root" ]; then
  echo "ERROR: --hermes-root PATH is required (e.g. /root/.hermes/hermes-agent)" >&2
  exit 2
fi

# The managed tools/python executable is the base interpreter, not the
# environment containing Telegram. Ask this checkout for its selected venv.
export HERMES_HOME="$home"
unset PYTHONHOME PYTHONPATH
if [[ -n ${HERMES_PYTHON:-} ]]; then
  PY=$HERMES_PYTHON
elif [[ -f $root/pm/environments.py ]]; then
  PY=$(python3 -IBS -c '
import sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root))
from pm.environments import project_python
print(project_python(root))' "$root") || {
    echo "ERROR: cannot select this Hermes environment; set HERMES_PYTHON to its environment/bin/python" >&2
    exit 1
  }
elif [[ -x $root/venv/bin/python ]]; then
  PY="$root/venv/bin/python"
else
  PY="$root/.venv/bin/python"
fi
if [[ ! -f $PY || ! -x $PY ]]; then
  echo "ERROR: no executable Hermes environment Python at $PY; set HERMES_PYTHON to its environment/bin/python" >&2
  exit 1
fi

exec "$PY" "$REPO_DIR/installer/install_telegram_legacy.py" "$@"
