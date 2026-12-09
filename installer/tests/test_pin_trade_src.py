"""Gateway trade-package pin: only plugins.trade moves to the designated tree."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from installer.pin_trade_src import install_trade_finder, resolve_trade


def _tree(path: Path, name: str, body: str) -> None:
    pkg = path / "plugins" / "trade"
    pkg.mkdir(parents=True)
    (path / "plugins" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / f"{name}.py").write_text(body)
    other = path / "plugins" / "other"
    other.mkdir()
    (other / "__init__.py").write_text("")
    (other / "mod.py").write_text("MARKER = 'other'\n")


def test_trade_resolves_from_designated_tree_not_the_first_sys_path(tmp_path, monkeypatch):
    install = tmp_path / "install"
    phase1 = tmp_path / "phase1"
    _tree(install, "wizard", "MARKER = 'install'\n")
    _tree(phase1, "wizard", "MARKER = 'phase1'\n")
    monkeypatch.setenv("HERMES_PYTHON_SRC_ROOT", str(phase1))
    sys.path.insert(0, str(install))
    install_trade_finder(str(phase1))
    origin = resolve_trade("plugins.trade.wizard")
    assert origin == str(phase1 / "plugins" / "trade" / "wizard.py")
    mod = importlib.import_module("plugins.trade.wizard")
    assert mod.MARKER == "phase1"
    other = importlib.import_module("plugins.other.mod")
    assert other.MARKER == "other"
    assert Path(other.__file__).is_relative_to(install)
