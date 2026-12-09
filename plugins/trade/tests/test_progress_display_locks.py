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
