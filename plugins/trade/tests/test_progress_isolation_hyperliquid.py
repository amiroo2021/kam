"""Execution-isolation tests for Hyperliquid perp ladder progress.

The REAL ``_execute_ladder`` runs. The venue seam is
``exchange_client.bulk_orders`` (one call per CANCEL_BATCH_SIZE chunk).
Each scenario runs with and without ``on_progress`` and asserts identical
chunk submissions and results.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_hyperliquid_agent as hl


CANDIDATE = {
    "route_symbol": "BTC",
    "public_symbol": "BTC",
    "size_increment": "0.001",
    "szDecimals": 3,
}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTC",
        "side": "buy",
        "distribution": "uniform",
        "order_count": str(count),
        "total_volume": "1",
        "start_price": "60000",
        "end_price": "59000",
    }
    if progress is not None:
        body["on_progress"] = progress
    return body


def _orders(count: int) -> List[Dict[str, Any]]:
    return [{"coin": "BTC", "is_buy": True, "sz": Decimal("0.01"),
             "limit_px": Decimal("60000") - i, "order_type": {"limit": {"tif": "Gtc"}},
             "reduce_only": False} for i in range(count)]


class _FakeExchange:
    def __init__(self, calls: List[str]):
        self._calls = calls

    def bulk_orders(self, orders, *a, **k):
        self._calls.append(json.dumps(
            [{"sz": str(o.get("sz")), "px": str(o.get("limit_px"))} for o in orders],
            sort_keys=True,
        ))
        return {
            "status": "ok",
            "response": {"data": {"statuses": [
                {"resting": {"oid": 9000 + i}} for i in range(len(orders))
            ]}},
        }


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(hl, "_fetch_perp_market_candidates", lambda: [dict(CANDIDATE)])
    monkeypatch.setattr(hl, "_resolve_instrument_candidate", lambda requested, candidates: (dict(CANDIDATE), ""))
    monkeypatch.setattr(hl, "_build_ladder_order_requests",
                        lambda **kw: (_orders(int(kw["order_count"])), Decimal("1")))
    monkeypatch.setattr(hl.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, progress=None):
    calls: List[str] = []
    fake = _FakeExchange(calls)
    with mock.patch.object(hl, "_build_exchange_client", return_value=(fake, "0xabc", "secret")):
        resp = hl._execute_ladder("amiroo", _request(count, progress))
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
    assert on_c == off_c, "bulk_orders submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_bulk_orders_invariant():
    frames, calls, resp = _pair(3)
    assert len(calls) == 1
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 3
    assert frames[-1]["status"] in {"acknowledged", "complete"}
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(3, raising=True)
    assert len(calls) == 1
