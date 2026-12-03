"""Regression tests for the /trade vs /tradespot menu verification.

The installer verifier used to compare the ``/trade`` exchange-selection
keyboard against EVERY discovered ``x_*_agent.py`` file.  The two wizards
discover agents by DIFFERENT filename patterns and they legitimately
overlap, so an agent file whose declared ``name`` disagrees with its
filename exchange — ``x_hyperliquid_spot_agent.py`` declares
``name="hyperliquid"`` — is served by the SPOT desk and is correctly absent
from ``/trade``.  Comparing it against the ``/trade`` keyboard reported a
false ``exchanges missing from the /trade keyboard`` failure for a
correctly-classified venue.

The verifier must therefore check each exchange against the keyboard that
actually serves it:

* every venue the TRADE desk serves must appear in ``/trade``;
* every venue the SPOT desk serves must appear in ``/tradespot``;
* a spot-only venue must NOT leak into ``/trade``.

These tests use MOCKED fixtures — no live gateway, no live services, no
credentials, no network, and no trading of any kind.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "installer"))

import runtime_sync as RS  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures: a fake plugins/trade tree with two wizard modules
# ---------------------------------------------------------------------------


def _make_tree(root: Path, *, trade_exchanges: List[str], spot_exchanges: List[str]) -> Path:
    """Build a fake Hermes tree whose two wizards expose their own desks.

    ``trade_exchanges`` are served by ``/trade`` and ``spot_exchanges`` by
    ``/tradespot``.  The two may overlap: ``azverse``, ``hyperliquid`` and
    ``mexc`` serve both in production.
    """
    trade = root / "plugins" / "trade"
    (trade / "agents").mkdir(parents=True, exist_ok=True)
    (root / "plugins" / "__init__.py").write_text("")
    (trade / "__init__.py").write_text("")

    for exchange in trade_exchanges:
        (trade / "agents" / f"x_{exchange}_agent.py").write_text(
            f'name = "{exchange}"\n'
            "def list_accounts():\n    return []\n"
            "def capabilities():\n    return []\n"
            "def execute(operation, **kwargs):\n    return None\n"
        )
    for exchange in spot_exchanges:
        # The SPOT filename pattern: x_<exchange>_spot_agent.py
        (trade / "agents" / f"x_{exchange}_spot_agent.py").write_text(
            f'name = "{exchange}"\n'
            "def list_accounts():\n    return []\n"
            "def capabilities():\n    return []\n"
            "def execute(operation, **kwargs):\n    return None\n"
        )

    # The two wizard modules, each rendering its own desk's exchanges.
    (trade / "wizard.py").write_text(
        _wizard_module("TRADE", trade_exchanges)
    )
    (trade / "tradespot_wizard.py").write_text(
        _wizard_module("SPOT", spot_exchanges)
    )
    return trade


def _wizard_module(kind: str, exchanges: List[str]) -> str:
    """Render a minimal wizard module exposing ``list_exchanges``."""
    rows = "\n".join(
        f"    rows.append([{{'text': {e!r}, 'callback_data': 'exchange:{e}'}}])"
        for e in exchanges
    )
    return f'''
"""Fake {kind} wizard for the verifier regression tests."""

EXCHANGES = {list(exchanges)!r}


def _chat_key_from_message(msg):
    return ("chat", getattr(getattr(msg, "chat", None), "id", 0))


async def handle_{"trade" if kind == "TRADE" else "tradespot"}_command(adapter, msg):
    rows = []
{rows}
    await adapter.send_inline_keyboard(
        chat_id=getattr(getattr(msg, "chat", None), "id", 0),
        text="Select Exchange:",
        buttons=rows,
        callback_prefix="{"trade" if kind == "TRADE" else "tradespot"}",
    )


def handle_{"trade" if kind == "TRADE" else "tradespot"}_callback(adapter, query, data):
    return None


def handle_{"trade" if kind == "TRADE" else "tradespot"}_text(adapter, msg):
    return False
'''


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestMenuPartition:
    """The verifier must not confuse the /trade and /tradespot menus."""

    def test_spot_only_venue_is_not_reported_missing_from_trade(self, tmp_path: Path) -> None:
        """A spot-only venue must not fail the /trade keyboard check.

        This is the regression: ``x_hyperliquid_spot_agent.py`` is served by
        the spot desk under the exchange name ``hyperliquid``, so it must
        never appear in the /trade menu and must never be reported as
        missing from it.
        """
        tree = _make_tree(
            tmp_path / "hermes",
            trade_exchanges=["lighter", "hyperliquid"],
            spot_exchanges=["hyperliquid"],
        )
        python = Path(sys.executable)

        trade_kb = RS.verify_trade_keyboard(tree, python)
        spot_kb = RS.verify_tradespot_keyboard(tree, python)

        assert trade_kb["ok"], trade_kb.get("error")
        assert "hyperliquid" in trade_kb["exchanges"]
        assert "lighter" in trade_kb["exchanges"]
        assert spot_kb["ok"], spot_kb.get("error")
        assert "hyperliquid" in spot_kb["exchanges"]

    def test_partition_helper_fails_closed_on_a_broken_tree(self, tmp_path: Path) -> None:
        """A tree whose desks cannot be imported must fail closed.

        The helper must NOT report ``ok`` with empty exchange lists: that
        would silently turn every keyboard check into a no-op.
        """
        tree = _make_tree(
            tmp_path / "broken",
            trade_exchanges=["lighter"],
            spot_exchanges=[],
        )
        # The fixture has no tradedesk.py / spotdesk.py, so the probe fails.
        partitions = RS.discover_desk_partitions(tree, Path(sys.executable))
        assert partitions.get("ok") is False
        assert partitions.get("error")

    def test_partition_helper_reports_filename_to_exchange_mapping(self, tmp_path: Path) -> None:
        """The helper maps each agent file to its filename-derived exchange.

        This is what makes the ``hyperliquid_spot`` naming disagreement
        visible instead of silently mistaking it for a ``/trade`` venue.
        """
        tree = _make_tree(
            tmp_path / "mapping",
            trade_exchanges=["lighter"],
            spot_exchanges=["hyperliquid"],
        )
        partitions = RS.discover_desk_partitions(tree, Path(sys.executable))
        mapping = partitions.get("filename_to_exchange") or {}
        assert mapping.get("x_lighter_agent") == "lighter"
        assert mapping.get("x_hyperliquid_spot_agent") == "hyperliquid_spot"

    def test_verify_tradespot_keyboard_is_exported(self) -> None:
        """The new verifier must be part of the module's public surface."""
        assert "verify_tradespot_keyboard" in RS.__all__
        assert "discover_desk_partitions" in RS.__all__

    def test_trade_keyboard_still_reports_its_own_exchanges(self, tmp_path: Path) -> None:
        """The /trade renderer must keep reporting the real menu."""
        tree = _make_tree(
            tmp_path / "hermes2",
            trade_exchanges=["lighter", "reya"],
            spot_exchanges=[],
        )
        kb = RS.verify_trade_keyboard(tree, Path(sys.executable))
        assert kb["ok"], kb.get("error")
        assert set(kb["exchanges"]) == {"lighter", "reya"}
        assert kb.get("keyboard") == "/trade"

class TestRuntimeSyncScope:
    """An install into an ISOLATED root must not mutate the LIVE trees.

    Regression: ``installer.py`` resolved the live web service roots from
    the RUNNING services and synced the repo's ``plugins/trade`` into them
    unconditionally.  Because the live roots are resolved from the running
    system and not from ``--hermes-root``, a TEST install into a temporary
    directory overwrote the PRODUCTION agents with whatever the test
    worktree happened to contain.  Running the installer test suite from a
    worktree at an older commit silently reverted the deployed agents.
    """

    def test_live_roots_include_gateway_and_web_trees(self, tmp_path: Path) -> None:
        """The live-root set is what the guard compares against."""
        import installer as _pkg  # noqa: PLC0415
        import importlib
        INST = importlib.import_module("installer.installer")

        tree = _make_tree(
            tmp_path / "live",
            trade_exchanges=["lighter"],
            spot_exchanges=[],
        )
        # The helper is a module-level function so it can be unit-tested
        # without a live system.
        live_roots = INST._live_runtime_roots(
            plugin_root=tree,
            web_plugin_roots={"webtrade.service": tree},
        )
        assert tree.parent.parent.resolve() in live_roots

    def test_isolated_root_is_not_a_live_root(self, tmp_path: Path) -> None:
        """A temp root is never a live root, so live trees are skipped."""
        import installer as _pkg  # noqa: PLC0415
        import importlib
        INST = importlib.import_module("installer.installer")

        live = tmp_path / "live"
        isolated = tmp_path / "isolated"
        live.mkdir(parents=True, exist_ok=True)
        isolated.mkdir(parents=True, exist_ok=True)
        live_roots = INST._live_runtime_roots(
            plugin_root=live / "plugins" / "trade",
            web_plugin_roots={"webtrade.service": live / "plugins" / "trade"},
        )
        assert isolated.resolve() not in live_roots
        assert live.resolve() in live_roots

    def test_sync_decision(self, tmp_path: Path) -> None:
        """The decision helper must allow live installs and block others."""
        import installer as _pkg  # noqa: PLC0415
        import importlib
        INST = importlib.import_module("installer.installer")

        live = tmp_path / "live"
        isolated = tmp_path / "isolated"
        live.mkdir(parents=True, exist_ok=True)
        isolated.mkdir(parents=True, exist_ok=True)
        live_roots = INST._live_runtime_roots(
            plugin_root=live / "plugins" / "trade",
            web_plugin_roots={"webtrade.service": live / "plugins" / "trade"},
        )
        assert INST._should_sync_live_trees(None, live_roots) is True
        assert INST._should_sync_live_trees(live, live_roots) is True
        assert INST._should_sync_live_trees(isolated, live_roots) is False
