#!/usr/bin/env python3
"""Telegram-only KAM installer for the pre-TradeCore classic line.

Installs exactly the Telegram ``/trade`` and ``/tradespot`` surfaces into an
explicit Hermes tree. Not installed: WebTrade, WebTrade2, WebBacktest, the
trademenu web app, /backtest, /fibolearn, systemd units, web passwords.

Preserved unchanged: exchange agents, TradeDesk, SpotDesk, ladder execution,
wizard and trading logic (the payload is the static import closure of the
wizards and all agents, minus web-only modules).

Usage (normally through ./install_telegram_legacy.sh):
  install_telegram_legacy.sh --hermes-root /root/.hermes/hermes-agent \
      [--hermes-home /root/.hermes] [--dry-run] [--skip-deps] [--allow-existing]

Nothing here starts, stops or restarts a service. Restart the Hermes gateway
yourself after a successful install.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

INSTALLER_DIR = Path(__file__).resolve().parent
REPO_ROOT = INSTALLER_DIR.parent
sys.path.insert(0, str(INSTALLER_DIR))

import kamlib as K  # noqa: E402
import install_trade as IT  # noqa: E402  (SDK manifest, config + menu helpers)
from patchspecs import TELEGRAM_ADAPTER, helper_specs, trade_adapter_specs  # noqa: E402

PAYLOAD_LIST = INSTALLER_DIR / "legacy_telegram_payload.txt"
PLUGIN_SRC = REPO_ROOT / "plugins" / "trade"
PLUGIN_DST_REL = Path("plugins") / "trade"
MIN_PYTHON = (3, 11)

WEBTRADE_STUB = (
    '"""WebTrade package stub for the Telegram-only install.\n\n'
    "The WebTrade web app is intentionally not installed. marketdata.py is\n"
    'importable on its own (candles.py uses it for exchange candle fetches)."""\n'
)

WEB_FORBIDDEN_PREFIXES = ("webtrade2/", "webbacktest/", "trademenu/", "tests/", "static/")
WEB_FORBIDDEN_FILES = {
    "webtrade/app.py",
    "webtrade/auth.py",
    "webtrade/config.py",
    "webtrade/formatting.py",
    "webtrade/preview_plans.py",
    "webtrade/service.py",
    "webtrade/__main__.py",
    "webtrade/__init__.py",
    "backtest_wizard.py",
    "fibolearn_wizard.py",
}

# Telegram seams: the trade blocks carry a /backtest section after the trade
# section. Each entry cuts the block at that marker; the marker must be unique.
CUT_AT = {
    "callback dispatch": 'if data.startswith("backtest:"):',
    "wizard text interception": (
        "try:\n    from plugins.trade.backtest_wizard import handle_backtest_text"
    ),
    "slash command dispatch": '    if cmd_body == "backtest":',
}
DROP_SEAMS = {"backtest text interception"}


def _say(msg: str = "") -> None:
    print(msg)


def _ok(msg: str) -> None:
    print(f"    [ok] {msg}")


def _skip(msg: str) -> None:
    print(f"    [skip] {msg}")


def _step(msg: str) -> None:
    print(f"==> {msg}")


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


def preflight(hermes_root: Path, allow_existing: bool) -> Path:
    """Validate the explicit Hermes tree. Use the environment interpreter selected by the shell launcher."""
    _step("Preflight")
    if not (hermes_root / "hermes_cli" / "__init__.py").is_file():
        raise K.InstallError(f"not a Hermes tree (no hermes_cli): {hermes_root}")
    adapter = hermes_root / TELEGRAM_ADAPTER
    if not adapter.is_file():
        raise K.InstallError(f"Telegram adapter not found: {adapter}")
    _ok(f"Hermes tree: {hermes_root}")
    _ok(f"Telegram adapter: {adapter.relative_to(hermes_root)}")

    python_exe = Path(sys.executable)  # do not resolve the venv's symlink to the base Python
    if sys.prefix == sys.base_prefix or not (Path(sys.prefix) / "pyvenv.cfg").is_file():
        raise K.InstallError("not a Hermes dependency environment: " + str(python_exe)
                             + "; set HERMES_PYTHON to the environment's bin/python, not the base Python")
    if sys.version_info < MIN_PYTHON:
        raise K.InstallError(f"Hermes Python {sys.version.split()[0]} is older than {MIN_PYTHON}")
    _ok(f"Hermes Python {sys.version.split()[0]}: {python_exe}")
    _ok(f"Dependency environment: {sys.prefix}")

    existing = hermes_root / PLUGIN_DST_REL
    if existing.exists() and not allow_existing:
        raise K.InstallError(
            f"{existing} already exists. This installer targets a tree without a "
            "KAM plugin. Re-run with --allow-existing to overwrite the trade files "
            "(backups are kept)."
        )
    _ok("plugins/trade: " + ("absent" if not existing.exists() else "exists (--allow-existing)"))
    return python_exe


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


def read_payload() -> List[str]:
    rels = [
        line.strip()
        for line in PAYLOAD_LIST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    for rel in rels:
        if rel in WEB_FORBIDDEN_FILES or rel.startswith(WEB_FORBIDDEN_PREFIXES):
            raise K.InstallError(f"web-only file listed in Telegram payload: {rel}")
        if not (PLUGIN_SRC / rel).is_file():
            raise K.InstallError(f"payload file missing from repo: {rel}")
    return rels


def copy_payload(hermes_root: Path, backup_dir: Path, dry_run: bool) -> Dict[str, int]:
    _step("Plugin files (Telegram /trade + /tradespot only)")
    dst_root = hermes_root / PLUGIN_DST_REL
    counts = {"copied": 0, "unchanged": 0}
    items = [(rel, PLUGIN_SRC / rel) for rel in read_payload()]
    stub_dst = dst_root / "webtrade" / "__init__.py"
    for rel, src in items:
        dst = dst_root / rel
        if dst.is_file() and K.sha256_file(dst) == K.sha256_file(src):
            counts["unchanged"] += 1
            continue
        counts["copied"] += 1
        if dry_run:
            continue
        if dst.is_file():
            bk = backup_dir / PLUGIN_DST_REL / rel
            bk.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, bk)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    # The webtrade package is replaced by a stub so no web imports load.
    counts["copied"] += 1
    if not dry_run:
        stub_dst.parent.mkdir(parents=True, exist_ok=True)
        if stub_dst.is_file():
            bk = backup_dir / PLUGIN_DST_REL / "webtrade" / "__init__.py"
            bk.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stub_dst, bk)
        stub_dst.write_text(WEBTRADE_STUB, encoding="utf-8")
    _ok(f"{len(items)} payload files + webtrade stub "
        f"({counts['copied']} written, {counts['unchanged']} unchanged)")
    return counts


# ---------------------------------------------------------------------------
# Telegram adapter seams (/trade + /tradespot only)
# ---------------------------------------------------------------------------


def _trim_backtest(spec: Any) -> Any:
    marker = CUT_AT.get(spec.seam)
    if marker is None:
        return spec
    if spec.block.count(marker) != 1:
        raise K.InstallError(f"seam {spec.seam!r}: backtest marker not unique in block")
    kept = spec.block[: spec.block.index(marker)]
    for forbidden in ("backtest_wizard", "handle_backtest"):
        if forbidden in kept:
            raise K.InstallError(f"seam {spec.seam!r}: backtest code survived the cut")
    trimmed = copy.copy(spec)
    trimmed.block = kept
    return trimmed


def legacy_adapter_specs(hermes_root: Path) -> List[Any]:
    specs = [
        _trim_backtest(spec)
        for spec in trade_adapter_specs(hermes_root)
        if spec.seam not in DROP_SEAMS
    ]
    return specs + helper_specs(hermes_root)


def apply_adapter(hermes_root: Path, backup_dir: Path, python_exe: Path, dry_run: bool) -> None:
    _step("Telegram adapter seams (/trade, /tradespot)")
    target = hermes_root / TELEGRAM_ADAPTER
    text = target.read_text(encoding="utf-8")
    mutated = False
    for spec in legacy_adapter_specs(hermes_root):
        text, action, detail = K.apply_patch(text, spec)
        if action == "patched":
            mutated = True
            action = "would-patch" if dry_run else action
        _ok(f"[{spec.seam}] -> {action}")
    if not mutated:
        return
    if dry_run:
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target, backup_dir / "adapter.py")
    tmp = target.with_suffix(".py.kamtmp")
    tmp.write_text(text, encoding="utf-8")
    K.compile_check(python_exe, tmp)
    tmp.replace(target)
    _ok("adapter.py patched and syntax-checked")


# ---------------------------------------------------------------------------
# State, config, dependencies, verification
# ---------------------------------------------------------------------------


def write_install_state(hermes_home: Path, backup_dir: Path, dry_run: bool) -> None:
    _step("Install state")
    path = hermes_home / "kam" / "install_state.json"
    state: Dict[str, Any] = {}
    if path.is_file():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    if not isinstance(state, dict):
        state = {}
    state["installer"] = "install_telegram_legacy"
    state["profile"] = "telegram-only"
    state["capabilities"] = {"trade": True}
    state["installed_at"] = datetime.now(timezone.utc).isoformat()
    if dry_run:
        _ok(f"would write {path}")
        return
    if path.is_file():
        bk = backup_dir / "kam" / "install_state.json"
        bk.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, bk)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    _ok(f"wrote {path} (capabilities: trade)")


def verify_imports(hermes_root: Path, python_exe: Path) -> None:
    _step("Import check (Hermes venv)")
    mods = [
        "plugins.trade.wizard",
        "plugins.trade.tradespot_wizard",
        "plugins.trade.tradedesk",
        "plugins.trade.agents.x_aftermath_agent",
        "plugins.trade.spotdesk",
        "plugins.trade.candles",
    ]
    code = "import importlib,sys\nfor m in sys.argv[1:]: importlib.import_module(m)\nprint('imports ok')"
    proc = subprocess.run(
        [str(python_exe), "-c", code, *mods],
        cwd=str(hermes_root), capture_output=True, text=True,
        env={"PYTHONPATH": str(hermes_root), "PATH": "/usr/bin:/bin"},
    )
    if proc.returncode != 0:
        raise K.InstallError("import check failed:\n" + (proc.stderr or proc.stdout)[-1500:])
    _ok("wizard, tradespot_wizard, tradedesk, Aftermath agent, spotdesk, candles import")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description="Install Telegram /trade and /tradespot (legacy classic line)")
    ap.add_argument("--hermes-root", required=True, help="Hermes application tree (contains hermes_cli/)")
    ap.add_argument("--hermes-home", default=os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")), help="Hermes state directory")
    ap.add_argument("--dry-run", action="store_true", help="plan only, no writes")
    ap.add_argument("--skip-deps", action="store_true", help="do not install Python dependencies")
    ap.add_argument("--allow-existing", action="store_true", help="overwrite an existing plugins/trade tree")
    args = ap.parse_args(argv)

    hermes_root = Path(args.hermes_root).expanduser().resolve()
    hermes_home = Path(args.hermes_home).expanduser().resolve()
    _say(f"KAM Telegram-only installer (legacy classic) {'[DRY RUN]' if args.dry_run else ''}".rstrip())
    _say(f"  hermes_root: {hermes_root}")
    _say(f"  hermes_home: {hermes_home}")
    _say()
    try:
        python_exe = preflight(hermes_root, args.allow_existing)
        _say()
        if args.skip_deps:
            _skip("dependencies (--skip-deps)")
        else:
            IT.install_dependencies(python_exe, args.dry_run)
            if not args.dry_run and IT.C.yaml is None:
                # kamconfig was imported before pip installed PyYAML.
                from importlib import reload
                reload(IT.C)
        _say()
        backup_dir = hermes_home / "kam" / "backups" / "telegram-legacy" / K.backup_stamp()
        copy_payload(hermes_root, backup_dir, args.dry_run)
        _say()
        apply_adapter(hermes_root, backup_dir, python_exe, args.dry_run)
        _say()
        _step("Plugin enable and Telegram menu")
        cfg = IT.enable_plugin_in_config(hermes_home, backup_dir, args.dry_run)
        _ok(f"config: {cfg.get('action', cfg)}")
        menu = IT.ensure_telegram_menu_capacity(hermes_root, hermes_home, python_exe, args.dry_run)
        _ok(f"telegram menu: {menu.get('action', menu)}")
        _say()
        write_install_state(hermes_home, backup_dir, args.dry_run)
        _say()
        if not args.dry_run:
            verify_imports(hermes_root, python_exe)
            _say()
            _say(f"Backups: {backup_dir}")
        _say("Done. Restart the Hermes gateway normally so the adapter and plugin load.")
        return 0
    except (K.InstallError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
