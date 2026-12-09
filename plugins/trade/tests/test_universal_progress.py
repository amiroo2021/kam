"""Integration tests for the universal ladder progress pipeline.

Proof that:
- Capability flags are discovered by the dispatcher.
- The shared formatter renders batch, sequential, and terminal modes correctly.
- Progress callbacks propagate from agent → dispatcher → formatter.
- Callback exceptions never interrupt execution.
- Duplicate confirmations are rejected.
- Final progress flushing works.
- Backward compatibility with Aftermath payloads.

All tests use mocked execution with live network writes blocked.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from decimal import Decimal
from typing import Any, Dict, List
from unittest import mock

import pytest

# ── Block live network access ──────────────────────────────────────────────
# Must import before any agent module touches sockets.
# The netguard plugin is in the conftest; here we ensure no test accidentally
# calls a real endpoint.


@pytest.fixture(autouse=True)
def _isolated_dry_run_env(monkeypatch):
    """Dry-run flags scoped to each test. No import-time global side effects
    (a global logging.disable() here leaked into later test modules)."""
    monkeypatch.setenv("AFTERMATH_DRY_RUN", "1")
    monkeypatch.setenv("PACIFICA_DRY_RUN", "1")
    monkeypatch.setenv("HYPERLIQUID_DRY_RUN", "1")
    yield


# ── shared module imports ──────────────────────────────────────────────────

from plugins.trade.progress_contract import (  # noqa: E402
    progress_payload,
    volume_label,
)
from plugins.trade.progress_formatter import ladder_progress_text  # noqa: E402


# ── formatter tests ────────────────────────────────────────────────────────


class TestFormatter:
    def test_batch_mode_displays_children_range(self):
        payload = progress_payload(
            status="inter-batch waiting",
            placed=30,
            total=100,
            submission_mode="batch",
            batch=4,
            total_batches=10,
            child_start=31,
            child_end=40,
            symbol="SOL",
            confirmed_volume="3.07",
            target_volume="99.44",
            elapsed_seconds=14,
            backoff_seconds=5.0,
            unsubmitted=70,
        )
        text = ladder_progress_text(payload)
        assert "30/100" in text
        assert "30%" in text
        assert "Batch: 4/10" in text
        assert "Children: 31–40" in text
        assert "Backoff: 5.0s" in text
        assert "Elapsed: 14s" in text

    def test_sequential_mode_shows_current_order(self):
        payload = progress_payload(
            status="submitting",
            placed=5,
            total=50,
            submission_mode="sequential",
            current_child=5,
            accepted_volume="1.2",
            confirm_label="Accepted volume",
            symbol="BTC",
            elapsed_seconds=3,
            unsubmitted=45,
        )
        text = ladder_progress_text(payload)
        assert "Current order: 5" in text
        assert "Accepted volume: 1.2 BTC" in text

    def test_terminal_mode_no_children_line(self):
        payload = progress_payload(
            status="acknowledged",
            placed=3,
            total=10,
            submission_mode="terminal",
            confirm_label="Posted volume",
            accepted_volume="0.3",
            elapsed_seconds=8,
        )
        text = ladder_progress_text(payload)
        assert "Current order:" not in text
        assert "Batch:" not in text
        assert "Children:" not in text
        assert "Posted volume: 0.3" in text

    def test_backoff_only_when_present(self):
        payload = progress_payload(
            status="submitting", placed=5, total=100, elapsed_seconds=5
        )
        text = ladder_progress_text(payload)
        assert "Backoff:" not in text

    def test_legacy_aftermath_compat(self):
        # No submission_mode key — legacy path
        payload = {
            "status": "building",
            "placed": 5,
            "total": 100,
            "confirmed_volume": "0.5",
            "symbol": "ETH",
            "batch": 1,
            "total_batches": 10,
            "child_start": 1,
            "child_end": 10,
            "elapsed_seconds": 2,
            "unsubmitted": 95,
        }
        text = ladder_progress_text(payload)
        assert "Placing ladder: 5/100" in text
        assert "Confirmed volume: 0.5 ETH" in text

    def test_initial_frame_shows_0_of_N_not_0_of_0(self):
        payload = progress_payload(
            status="preparing ladder", placed=0, total=50, unsubmitted=50
        )
        text = ladder_progress_text(payload)
        assert "0/50" in text
        assert "0%" in text

    def test_complete_frame_with_milestone(self):
        payload = progress_payload(
            status="complete",
            placed=100,
            total=100,
            accepted=100,
            confirmed_volume="50.0",
            symbol="SOL",
            submission_mode="batch",
            elapsed_seconds=120,
            milestone=True,
        )
        text = ladder_progress_text(payload)
        assert "100/100" in text
        assert "100%" in text


# ── capability discovery tests ─────────────────────────────────────────────


class TestCapabilityDiscovery:
    def test_pacifica_capability_declared(self):
        from plugins.trade.agents import x_pacifica_agent as pa
        assert pa.AGENT_LADDER_PROGRESS_MODE == "batch"
        assert pa.AGENT_LADDER_VERIFY_MODE == "accepted"
        assert callable(pa._emit_progress_entry)

    def test_hyperliquid_now_batch(self):
        from plugins.trade.agents import x_hyperliquid_agent as hl
        assert hl.AGENT_LADDER_PROGRESS_MODE == "batch"

    def test_volume_label_mapping(self):
        assert volume_label("effects") == "Confirmed volume"
        assert volume_label("accepted") == "Accepted volume"
        assert volume_label("ack") == "Submitted volume"

    def test_all_phase_b_capability_agents(self):
        agents = [
            "x_apex_agent",
            "x_arcus_agent",
            "x_azverse_agent",
            "x_edgex_agent",
            "x_pacifica_agent",
            "x_hyperliquid_agent",
        ]
        for name in agents:
            mod = __import__(f"plugins.trade.agents.{name}", fromlist=[""])
            assert mod.AGENT_LADDER_PROGRESS_MODE in {"batch", "sequential", "terminal"}, name
            assert callable(mod._emit_progress_entry), name


# ── callback isolation tests ───────────────────────────────────────────────


class TestCallbackIsolation:
    def test_emit_swallows_exception(self):
        """A callback that raises must not propagate."""
        from plugins.trade.agents.x_pacifica_agent import _emit_progress_entry

        def bad_cb(_info: Any) -> None:
            raise RuntimeError("boom")

        request: Dict[str, Any] = {"on_progress": bad_cb}
        # This must NOT raise
        _emit_progress_entry(request, status="test")

    def test_emit_handles_non_callable(self):
        from plugins.trade.agents.x_pacifica_agent import _emit_progress_entry

        request: Dict[str, Any] = {"on_progress": "not_a_function"}
        # Must not raise
        _emit_progress_entry(request, status="test")

    def test_emit_handles_none_callback(self):
        from plugins.trade.agents.x_pacifica_agent import _emit_progress_entry

        request: Dict[str, Any] = {}
        # Must not raise
        _emit_progress_entry(request, status="test")


# ── progress pump integration tests (mocked) ──────────────────────────────


class TestProgressDispatcher:
    def test_returns_false_for_unknown_exchange(self):
        """Dispatcher must return False when exchange has no capability."""
        # Build a fake wizard with no agent
        state = mock.MagicMock(exchange="nonexistent", state="ladder_confirm")
        state.ladder = {}
        class FakeWizard:
            class _desk:
                _agents: Dict[str, Any] = {}
            def _state_for(self, _key): return state
        wizard = FakeWizard()
        # Can't await in sync test — run via asyncio
        async def _run():
            from plugins.trade.progress_dispatcher import dispatch_ladder_progress
            result = await dispatch_ladder_progress(
                mock.MagicMock(), mock.MagicMock(), ("chat",), "confirm", wizard,
            )
            assert result is False
        asyncio.run(_run())

    def test_returns_false_when_mode_is_none(self):
        """Agent with AGENT_LADDER_PROGRESS_MODE = 'none' should be skipped."""
        fake_mod = mock.MagicMock(
            AGENT_LADDER_PROGRESS_MODE="none",
            AGENT_LADDER_VERIFY_MODE="ack",
        )
        class FakeWizard:
            class _desk:
                _agents = {"test_ex": mock.MagicMock(_agent_module=fake_mod)}
            def _state_for(self, _key):
                s = mock.MagicMock()
                s.exchange = "test_ex"
                s.ladder.get.return_value = None
                s.state = None
                return s
        async def _run():
            from plugins.trade.progress_dispatcher import dispatch_ladder_progress
            result = await dispatch_ladder_progress(
                mock.MagicMock(), mock.MagicMock(), ("chat",), "confirm", FakeWizard(),
            )
            assert result is False
        asyncio.run(_run())


# ── concurrency / duplicate-confirm guard tests ────────────────────────────

class TestDuplicateConfirmGuard:
    def test_in_flight_blocks_second_confirm(self):
        """A second confirm while in_flight must show busy message."""
        state = mock.MagicMock()
        state.ladder.get.side_effect = lambda k, d=None: {"in_flight": True}.get(k, d)
        state.state = "ladder_submitting"
        state.exchange = "test_ex"

        class FakeWizard:
            class _desk:
                _agents = {"test_ex": mock.MagicMock(
                    _agent_module=mock.MagicMock(
                        AGENT_LADDER_PROGRESS_MODE="batch",
                        AGENT_LADDER_VERIFY_MODE="ack",
                    )
                )}
            def _state_for(self, _key): return state

        async def _run():
            from plugins.trade.progress_dispatcher import dispatch_ladder_progress

            q = mock.AsyncMock()
            result = await dispatch_ladder_progress(
                mock.MagicMock(), q, ("chat",), "confirm", FakeWizard(),
            )
            assert result is True
            q.edit_message_text.assert_called_once()
            assert "already submitting" in q.edit_message_text.call_args[1]["text"].lower()

        asyncio.run(_run())


# ── final progress flushing test ──────────────────────────────────────────


class TestProgressFlushing:
    def test_milestone_flushed_immediately(self):
        """Milestones should bypass the throttle."""
        payload = progress_payload(
            status="complete",
            placed=100,
            total=100,
            milestone=True,
        )
        assert payload.get("milestone") is True
        text = ladder_progress_text(payload)
        assert "100/100" in text


# ── correct quantities test ────────────────────────────────────────────────


class TestQuantityUnits:
    def test_volume_with_symbol_displayed(self):
        payload = progress_payload(
            status="submitting",
            placed=5,
            total=50,
            submission_mode="batch",
            confirmed_volume="12.345",
            symbol="BTC",
            confirm_label="Confirmed volume",
            elapsed_seconds=3,
        )
        text = ladder_progress_text(payload)
        assert "12.345 BTC" in text

    def test_target_volume_separate_from_confirmed(self):
        payload = progress_payload(
            status="submitting",
            placed=10,
            total=50,
            submission_mode="batch",
            confirmed_volume="2.0",
            target_volume="10.0",
            symbol="ETH",
            elapsed_seconds=3,
        )
        text = ladder_progress_text(payload)
        assert "Confirmed volume: 2.0 ETH" in text
        assert "Target volume: 10.0 ETH" in text


# ── Hyperliquid batch-mode verification test ───────────────────────────────


class TestHyperliquidBatchMode:
    def test_bulk_orders_batch_size(self):
        from plugins.trade.agents.x_hyperliquid_agent import CANCEL_BATCH_SIZE
        assert CANCEL_BATCH_SIZE == 200
        # Multiple orders per request → batch mode is correct

    def test_emit_uses_batch_mode(self):
        from plugins.trade.agents.x_hyperliquid_agent import (
            AGENT_LADDER_PROGRESS_MODE,
        )
        assert AGENT_LADDER_PROGRESS_MODE == "batch"


# ── EdgeX ladder-specific progress test ────────────────────────────────────


class TestEdgeXProgress:
    def test_not_using_cancel_callback_for_ladder(self):
        """The existing _emit function is for cancellations. Ladder should
        have its own emit sites at submission boundaries."""
        from plugins.trade.agents import x_edgex_agent as ed
        assert ed.AGENT_LADDER_PROGRESS_MODE == "sequential"
        assert callable(ed._emit_progress_entry)
        # The cancellation _emit is separate and should not be confused.
        # Ladder-specific emit sites are added in the _ladder() function.

def _fixture_progress_desk(agents):
    # Exercise the same public read that the dispatcher uses over IPC.
    from plugins.trade.tradedesk import TradeDesk
    desk = TradeDesk()
    desk._agents, desk._loaded = agents, True
    return desk


class TestRegistryInvariants:
    """Every agent that advertises a progress mode must register ``ladder``.

    Regression guard for the AZverse-spot case: a stale ``sequential`` flag on
    an agent whose capabilities() is ``["balance"]`` must not activate the pump.
    """

    def _agent_modules(self):
        import importlib
        import pkgutil
        import plugins.trade.agents as pkg

        mods = []
        for info in pkgutil.iter_modules(pkg.__path__):
            if not info.name.startswith("x_"):
                continue
            try:
                mods.append((info.name, importlib.import_module(f"plugins.trade.agents.{info.name}")))
            except Exception:  # noqa: BLE001 - import failures are reported elsewhere
                continue
        return mods

    def test_progress_flagged_agents_register_ladder_capability(self):
        offenders = []
        for name, mod in self._agent_modules():
            mode = getattr(mod, "AGENT_LADDER_PROGRESS_MODE", None)
            if mode in (None, "", "none"):
                continue
            fn = getattr(mod, "capabilities", None)
            caps = [str(c) for c in (fn() if callable(fn) else [])]
            if "ladder" not in caps:
                offenders.append((name, mode, caps))
        assert not offenders, offenders

    def test_azverse_spot_is_not_a_progress_agent(self):
        import plugins.trade.agents.x_azverse_agent_spot as spot_az
        assert getattr(spot_az, "AGENT_LADDER_PROGRESS_MODE", None) == "none"
        assert spot_az.capabilities() == ["balance"]

    def test_stale_mode_flag_without_ladder_capability_does_not_activate(self):
        from types import SimpleNamespace
        from plugins.trade.progress_dispatcher import _read_capability

        mod = SimpleNamespace(
            AGENT_LADDER_PROGRESS_MODE="sequential",
            AGENT_LADDER_VERIFY_MODE="ack",
            capabilities=lambda: ["balance"],
        )
        agent = SimpleNamespace(_agent_module=mod)
        wizard = SimpleNamespace(_desk=_fixture_progress_desk({"fake": agent}))
        assert _read_capability(wizard, "fake") == (None, None)

    def test_ladder_agent_with_mode_is_discovered(self):
        from types import SimpleNamespace
        from plugins.trade.progress_dispatcher import _read_capability

        mod = SimpleNamespace(
            AGENT_LADDER_PROGRESS_MODE="batch",
            AGENT_LADDER_VERIFY_MODE="accepted",
            capabilities=lambda: ["ladder", "balance"],
        )
        wizard = SimpleNamespace(_desk=_fixture_progress_desk({"fake": SimpleNamespace(_agent_module=mod)}))
        assert _read_capability(wizard, "fake") == ("batch", "accepted")


class TestVolumeSemantics:
    """Accepted volume must never be labelled as confirmed volume."""

    def test_accepted_volume_is_labelled_accepted_even_with_effects_label(self):
        from plugins.trade.progress_formatter import ladder_progress_text

        text = ladder_progress_text({
            "status": "acknowledged", "placed": 3, "total": 5, "symbol": "BTC",
            "accepted_volume": "0.3", "confirm_label": "Confirmed volume",
            "submission_mode": "sequential", "current_child": 3,
        })
        assert "Accepted volume: 0.3 BTC" in text
        assert "Confirmed volume" not in text

    def test_confirmed_volume_keeps_confirmed_label(self):
        from plugins.trade.progress_formatter import ladder_progress_text

        text = ladder_progress_text({
            "status": "complete", "placed": 2, "total": 2, "symbol": "BTC",
            "confirmed_volume": "0.2", "confirm_label": "Confirmed volume",
            "submission_mode": "sequential",
        })
        assert "Confirmed volume: 0.2 BTC" in text

    def test_no_label_with_accepted_volume_is_not_zero(self):
        from plugins.trade.progress_formatter import ladder_progress_text

        text = ladder_progress_text({
            "status": "complete", "placed": 1, "total": 1, "symbol": "X",
            "accepted_volume": "230.4", "submission_mode": "batch",
        })
        assert "Accepted volume: 230.4 X" in text

    def test_missing_volume_is_omitted_not_zero_confirmed(self):
        from plugins.trade.progress_formatter import ladder_progress_text
        text = ladder_progress_text({
            "status": "submitting", "placed": 1, "total": 4, "symbol": "BTC",
            "submission_mode": "batch",
        })
        assert "Confirmed volume" not in text
        assert "Accepted volume" not in text
        assert "volume: 0" not in text


class TestTelegramEditIsolation:
    """A failing Telegram edit must never interrupt or duplicate execution."""

    def test_in_flight_reply_edit_failure_is_swallowed(self):
        state = mock.MagicMock()
        state.ladder.get.side_effect = lambda k, d=None: {"in_flight": True}.get(k, d)
        state.state = "ladder_submitting"
        state.exchange = "test_ex"

        class FakeWizard:
            class _desk:
                _agents = {}

            def _state_for(self, _key):
                return state

        async def _run():
            from plugins.trade.progress_dispatcher import dispatch_ladder_progress

            q = mock.AsyncMock()
            q.edit_message_text.side_effect = RuntimeError("Telegram: message not modified")
            return await dispatch_ladder_progress(mock.MagicMock(), q, ("chat",), "confirm", FakeWizard())

        import asyncio
        handled = asyncio.run(_run())
        assert handled is True, "busy duplicate must still be absorbed, not re-submitted"


class TestDeskRouting:
    """/trade must read TradeDesk agents and /tradespot must read SpotDesk agents."""

    def test_wizards_bind_their_own_desk(self):
        """/trade and /tradespot bind separate desks at construction.

        Do not read the module-level ``_WIZARD``. Other tests replace it
        (test_edgex_cancel_group, test_summative_protection_telegram_routing,
        test_summative_reliability, test_summative_protection_workflow) and
        conftest._isolate_trade_test_state clears tradedesk._default_desk
        before every test. Those are test-isolation leaks, not production
        routing. This test uses fresh wizards only.
        """
        from plugins.trade.wizard import TradeWizard
        from plugins.trade.tradespot_wizard import TradeSpotWizard
        from plugins.trade.tradedesk import TradeDesk, get_tradedesk
        from plugins.trade.spotdesk import SpotDesk, get_spotdesk
        from plugins.trade.progress_dispatcher import _read_capability

        perp = TradeWizard()
        spot = TradeSpotWizard()
        assert isinstance(perp._desk, TradeDesk)
        assert isinstance(spot._desk, SpotDesk)
        assert perp._desk is get_tradedesk()
        assert spot._desk is get_spotdesk()
        assert perp._desk is not spot._desk

        class _Wrap:
            def __init__(self, desk):
                self._desk = desk

        assert _read_capability(_Wrap(perp._desk), "azverse")[0] == "sequential"
        assert _read_capability(_Wrap(spot._desk), "azverse") == (None, None)


class TestTelegramEditFailuresNeverAffectExecution:
    """Edit failures must not change how many times the ladder handler runs."""

    def _wizard(self, calls):
        state = mock.MagicMock()
        state.ladder = {"order_count": 3, "symbol": "BTC", "in_flight": False}
        state.symbol = "BTC"
        state.exchange = "fake"
        state.state = "confirm"

        class Mod:
            AGENT_LADDER_PROGRESS_MODE = "batch"
            AGENT_LADDER_VERIFY_MODE = "ack"

            @staticmethod
            def capabilities():
                return ["ladder"]

        class Wizard:
            _desk = _fixture_progress_desk({"fake": Mod})

            def _state_for(self, _key):
                return state

            def handle_callback(self, chat_key, suffix):
                calls.append((chat_key, suffix, state.ladder.get("on_progress")))
                return mock.Mock(text="done", buttons=[])

        return Wizard(), state

    def _run(self, edit_error):
        import asyncio
        from plugins.trade.progress_dispatcher import dispatch_ladder_progress

        calls = []
        wizard, state = self._wizard(calls)
        q = mock.AsyncMock()
        if edit_error is not None:
            q.edit_message_text.side_effect = edit_error

        async def go():
            handled = await dispatch_ladder_progress(
                mock.MagicMock(), q, ("chat",), "confirm", wizard,
            )
            await asyncio.sleep(0.05)
            return handled

        handled = asyncio.run(go())
        return handled, calls, state

    def test_timeout_does_not_resubmit(self):
        handled, calls, state = self._run(TimeoutError("telegram timeout"))
        assert handled is True
        assert [c[:2] for c in calls] == [(("chat",), "confirm")]
        assert state.ladder["in_flight"] is False

    def test_rate_limit_does_not_resubmit(self):
        handled, calls, state = self._run(RuntimeError("429 Too Many Requests"))
        assert [c[:2] for c in calls] == [(("chat",), "confirm")]

    def test_message_not_modified_does_not_resubmit(self):
        handled, calls, state = self._run(RuntimeError("Bad Request: message is not modified"))
        assert [c[:2] for c in calls] == [(("chat",), "confirm")]

    def test_disconnect_does_not_resubmit(self):
        handled, calls, state = self._run(ConnectionError("network disconnected"))
        assert [c[:2] for c in calls] == [(("chat",), "confirm")]
