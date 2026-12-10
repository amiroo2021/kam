"""Pin plugins.trade to one tree without reordering the rest of sys.path.

Used only by the gateway unit. Other packages keep normal import order.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType


class TradeTreeFinder:
    """Resolve plugins.trade and its children from one directory only."""

    def __init__(self, root: str) -> None:
        self.root = Path(root)

    def find_spec(self, fullname, path, target=None):
        if fullname != "plugins.trade" and not fullname.startswith("plugins.trade."):
            return None
        rel = Path(*fullname.split("."))
        base = self.root / rel
        py = base.with_suffix(".py")
        init = base / "__init__.py"
        if py.is_file():
            return importlib.util.spec_from_file_location(fullname, py)
        if init.is_file():
            return importlib.util.spec_from_file_location(
                fullname, init, submodule_search_locations=[str(base)]
            )
        loader = importlib.machinery.SourceFileLoader(fullname, str(py))
        return importlib.machinery.ModuleSpec(fullname, loader, origin=str(py))


def install_trade_finder(root: str) -> TradeTreeFinder:
    finder = TradeTreeFinder(root)
    sys.meta_path.insert(0, finder)
    return finder


def record_loaded(names: list[str], dest: str) -> None:
    """Write module path and hash only. Never write environment values."""
    import hashlib
    import importlib
    import json

    rows = []
    for name in names:
        try:
            module = importlib.import_module(name)
            origin = getattr(module, "__file__", None)
            digest = None
            if origin:
                digest = hashlib.sha256(Path(origin).read_bytes()).hexdigest()
            rows.append({"module": name, "origin": origin, "sha256": digest})
        except Exception as exc:
            rows.append({"module": name, "error": type(exc).__name__})
    Path(dest).write_text(json.dumps(rows, indent=2), encoding="utf-8")


def resolve_trade(fullname: str) -> str | None:
    spec = importlib.util.find_spec(fullname)
    return None if spec is None else spec.origin


DIAGNOSTIC_MODULES = (
    "plugins.trade.wizard",
    "plugins.trade.tradedesk",
    "plugins.trade.canonical",
    "plugins.trade.agents.x_nado_agent",
    "plugins.trade.agents.nado_rate_limit",
    "plugins.trade.agents.x_aftermath_agent",
    "plugins.trade.agents._aftermath_sui_transport",
    "plugins.trade.progress_dispatcher",
    "plugins.trade.progress_formatter",
    "plugins.trade.summative_protection",
    "plugins.trade.summative_protection_exec",
    "plugins.trade.summative_protection_ui",
    "plugins.trade.summative_report_ui",
    "plugins.trade.portfolio_report",
    "plugins.trade.agents.x_vestmarkets_agent",
    "plugins.trade.agents.x_ondoperps_agent",
    "plugins.trade.agents.x_mexc_agent_spot",
)


def run_gateway(argv: list[str]) -> None:
    """Install the pin, then run hermes_cli.main in this process."""
    import os
    import runpy

    root = os.environ.get("HERMES_PYTHON_SRC_ROOT", "").strip()
    if root:
        install_trade_finder(root)
    record_loaded(
        list(DIAGNOSTIC_MODULES),
        os.environ.get(
            "HERMES_TRADE_IMPORT_LOG",
            "/root/.hermes/cache/scratch/trade-import-origins.json",
        ),
    )
    sys.argv = ["hermes_cli.main", *argv]
    runpy.run_module("hermes_cli.main", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    run_gateway(sys.argv[1:])
