"""Registration, display, and non-duplication locks for universal progress.

These tests do not place orders. They lock:
- Hyperliquid spot registers on SpotDesk, not TradeDesk.
- Aftermath progress returns before the shared dispatcher.
- The progress bar uses processed count (placed), not accepted count.
- Unknown status is not rendered as rejection.
"""
from __future__ import annotations

import inspect

from plugins.trade.progress_formatter import ladder_progress_text
from plugins.trade.spotdesk import SpotDesk
from plugins.trade.tradedesk import TradeDesk


def test_hyperliquid_spot_registers_on_spot_desk_only():
    spot = SpotDesk()
    spot._ensure_loaded()
    perp = TradeDesk()
    perp._ensure_loaded()
    spot_mod = spot._agents["hyperliquid"]
    perp_mod = perp._agents["hyperliquid"]
    assert spot_mod.__file__.endswith("x_hyperliquid_spot_agent.py")
    assert perp_mod.__file__.endswith("x_hyperliquid_agent.py")
    assert "hyperliquid_spot" not in perp._agents
    assert spot_mod.AGENT_LADDER_PROGRESS_MODE == "batch"
    assert "ladder" in spot_mod.capabilities()


def test_aftermath_dispatch_returns_before_universal_dispatcher():
    from plugins.trade import wizard

    src = inspect.getsource(wizard.handle_trade_callback)
    aftermath = src.index("_dispatch_aftermath_ladder_in_background")
    returned = src.index("return", aftermath)
    universal = src.index("dispatch_ladder_progress")
    assert aftermath < returned < universal


def test_bar_uses_processed_count_not_accepted_count():
    text = ladder_progress_text({
        "status": "acknowledged",
        "placed": 8,
        "accepted": 3,
        "rejected": 5,
        "total": 10,
        "symbol": "BTC",
        "submission_mode": "sequential",
        "current_child": 8,
    })
    assert "Placing ladder: 8/10 (80%)" in text
    assert "Accepted: 3" in text
    assert "Rejected: 5" in text
    assert "3/10" not in text


def test_unknown_status_is_not_labelled_rejected():
    text = ladder_progress_text({
        "status": "unknown",
        "placed": 4,
        "accepted": 1,
        "rejected": 0,
        "unknown": 3,
        "total": 4,
        "symbol": "ETH",
        "submission_mode": "batch",
    })
    assert "Status: unknown" in text
    assert "Unknown: 3" in text
    assert "Rejected: 0" in text
    assert "safe to retry" not in text.lower()
    assert "Outcome: Ambiguous submission" in text


def test_terminal_outcomes_are_explicit():
    from plugins.trade.progress_formatter import ladder_progress_text

    cases = [
        ({"status": "complete", "placed": 8, "total": 8, "accepted": 8, "rejected": 0, "symbol": "BTC"}, "Complete success"),
        ({"status": "complete", "placed": 8, "total": 8, "accepted": 5, "rejected": 3, "symbol": "BTC"}, "Partial success"),
        ({"status": "rejected", "placed": 8, "total": 8, "accepted": 0, "rejected": 8, "symbol": "BTC"}, "Total rejection"),
        ({"status": "unknown", "placed": 8, "total": 8, "accepted": 2, "unknown": 6, "symbol": "BTC"}, "Ambiguous submission"),
        ({"status": "acknowledged", "placed": 8, "total": 8, "accepted": 8, "symbol": "BTC"}, "Verification pending"),
        ({"status": "complete", "placed": 5, "total": 8, "accepted": 5, "rejected": 0, "unsubmitted": 3, "symbol": "BTC"}, "Interrupted submission"),
    ]
    for payload, label in cases:
        text = ladder_progress_text(payload)
        assert f"Outcome: {label}" in text, label
    in_progress = ladder_progress_text({"status": "submitting", "placed": 1, "total": 8, "symbol": "BTC"})
    assert "Outcome:" not in in_progress


def test_confirmed_volume_zero_is_not_shown_as_verified():
    from plugins.trade.progress_formatter import ladder_progress_text

    text = ladder_progress_text({
        "status": "complete", "placed": 2, "total": 2, "accepted": 2, "rejected": 0,
        "symbol": "BTC", "confirmed_volume": "0", "accepted_volume": "0.4",
        "confirm_label": "Confirmed volume",
    })
    assert "Confirmed volume" not in text
    assert "Accepted volume: 0.4 BTC" in text


def test_hyperliquid_spot_progress_uses_real_spotdesk():
    import asyncio
    from types import SimpleNamespace
    from unittest import mock

    from plugins.trade.progress_dispatcher import dispatch_ladder_progress
    from plugins.trade.spotdesk import SpotDesk

    desk = SpotDesk()
    desk._ensure_loaded()
    module = desk._agents["hyperliquid"]
    assert module.__file__.endswith("x_hyperliquid_spot_agent.py")
    assert module.AGENT_LADDER_PROGRESS_MODE == "batch"

    class Wizard:
        _desk = desk

        def __init__(self):
            self.calls = []

        def _state_for(self, _key):
            return SimpleNamespace(
                state="ladder_confirm",
                exchange="hyperliquid",
                symbol="BTC",
                ladder={"order_count": 2, "total_volume": "1"},
            )

        def handle_callback(self, _key, suffix):
            self.calls.append(suffix)
            return SimpleNamespace(text="preview only", buttons=[])

    wizard = Wizard()

    async def _run():
        query = mock.AsyncMock()
        handled = await dispatch_ladder_progress(
            mock.MagicMock(), query, ("chat",), "ladder_confirm:1", wizard,
        )
        await asyncio.sleep(0.05)
        return handled

    assert asyncio.run(_run()) is True
    assert wizard.calls == ["ladder_confirm:1"]


def test_initial_edit_does_not_delay_submission():
    import asyncio
    import time
    from types import SimpleNamespace
    from unittest import mock

    started = []

    class Agent:
        AGENT_LADDER_PROGRESS_MODE = "sequential"
        AGENT_LADDER_VERIFY_MODE = "ack"

        @staticmethod
        def capabilities():
            return ["ladder"]

    class Wizard:
        class _desk:
            _agents = {"azverse": Agent()}

            @classmethod
            def progress_capability(cls, exchange):
                agent = cls._agents[exchange]
                return agent.AGENT_LADDER_PROGRESS_MODE, agent.AGENT_LADDER_VERIFY_MODE

            @staticmethod
            def _ensure_loaded():
                return None

        def _state_for(self, _key):
            return SimpleNamespace(
                state="ladder_confirm",
                exchange="azverse",
                symbol="BTC",
                ladder={"order_count": 1, "total_volume": "1"},
            )

        def handle_callback(self, _key, suffix):
            started.append(time.monotonic())
            return SimpleNamespace(text="ok", buttons=[])

    async def _run():
        query = mock.AsyncMock()

        async def _slow(*_args, **_kwargs):
            await asyncio.sleep(0.4)

        query.edit_message_text.side_effect = _slow
        t0 = time.monotonic()
        from plugins.trade.progress_dispatcher import dispatch_ladder_progress

        handled = await dispatch_ladder_progress(
            mock.MagicMock(), query, ("chat",), "confirm", Wizard(),
        )
        await asyncio.sleep(0.05)
        delay = started[0] - t0 if started else 99
        await asyncio.sleep(0.5)
        return handled, delay

    handled, delay = asyncio.run(_run())
    assert handled is True
    assert delay < 0.2
