"""Execution-isolation tests for MT5 ladder progress (terminal mode).

The REAL ``_execute_ladder`` runs (validation, symbol matching, lot
conversion, broker limit checks, the per-child placement loop and result
construction). The venue seam is the bridge client reached through
``_with_bridge``; a fake async bridge records every ``place_pending_order``
call. Each scenario runs with and without ``on_progress`` and asserts
identical placement calls and an identical final result.
"""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_mt5_agent as mt5


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "XAUUSD",
        "side": "buy",
        "distribution": "uniform",
        "order_count": str(count),
        "total_volume": "30",
        "start_price": "2000",
        "end_price": "1900",
    }
    if progress is not None:
        body["on_progress"] = progress
    return body


SYMBOL_INFO = {
    "contract_size": Decimal("100"),
    "volume_step": Decimal("0.01"),
    "tick_size": Decimal("0.1"),
    "volume_min": Decimal("0.01"),
    "volume_max": Decimal("100"),
    "point": Decimal("0.1"),
}


class _FakeBridge:
    def __init__(self, calls: List[str]):
        self._calls = calls

    async def get_symbols(self):
        return ["XAUUSD"]

    async def get_symbol_info(self, symbol):
        return dict(SYMBOL_INFO)

    async def get_tick(self, symbol):
        return {"bid": 2000.0, "ask": 2000.1}

    async def get_positions(self):
        return []

    async def get_orders(self):
        return []

    async def place_pending_order(self, *a, **k):
        self._calls.append(json.dumps([str(x) for x in a], default=str))
        return {"retcode": 0, "order": 1000 + len(self._calls)}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(mt5, "_resolve_symbol", lambda creds, requested: "")
    monkeypatch.setattr(mt5.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, progress=None):
    calls: List[str] = []
    bridge = _FakeBridge(calls)

    def fake_with_bridge(creds, kind, op, *a, **k):
        return asyncio.run(op(bridge, None, None))

    with mock.patch.object(mt5, "_with_bridge", side_effect=fake_with_bridge):
        resp = mt5._execute_ladder({"alias": "amiroo"}, _request(count, progress))
    return calls, resp


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
        "ladder": repr(resp.ladder),
    }


def _pair(count: int, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count)
    on_c, on = _run(count, progress=explode if raising else capture)
    assert on_c == off_c, "placement calls changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_terminal_mode_initial_and_final_only():
    frames, calls, resp = _pair(3)
    assert calls, "the ladder must place orders through the bridge"
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 3
    assert frames[-1]["status"] == "complete"
    assert all(f["submission_mode"] == "terminal" for f in frames)


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(3, raising=True)
    assert calls
