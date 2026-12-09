"""Execution-isolation tests for Raydium ladder progress.

The REAL ``_execute_ladder`` runs (validation, metadata resolution, child
planning, the sequential per-child loop, bookkeeping, verification and result
construction). The venue seam is ``_submit_order`` (one call per child).
Each scenario runs with and without ``on_progress`` and asserts identical
per-child submissions and an identical final result.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_raydium_agent as ray


METADATA = {
    "symbol": "SOLUSDC",
    "price_precision": 2,
    "size_precision": 3,
    "min_quantity": Decimal("0.001"),
    "min_notional": Decimal("5"),
}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "SOLUSDC",
        "side": "buy",
        "distribution": "uniform",
        "order_count": str(count),
        "total_volume": "1",
        "start_price": "100",
        "end_price": "90",
    }
    if progress is not None:
        body["on_progress"] = progress
    return body


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(ray, "_lookup_credentials", lambda account: {"account": account, "key": "k"})
    monkeypatch.setattr(ray, "_resolve_request_value",
                        lambda request, key, aliases=None: request.get(key))
    monkeypatch.setattr(ray, "_resolve_symbol_metadata", lambda symbol: dict(METADATA))
    monkeypatch.setattr(ray, "_build_raydium_ladder_children",
                        lambda **kw: ([{"size": Decimal("0.1"), "price": Decimal("100") - i}
                                       for i in range(int(kw["order_count"]))], Decimal("1"), 0))
    monkeypatch.setattr(ray, "_verify_order", lambda orders, **kw: (True, 1000))
    monkeypatch.setattr(ray.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, submit, progress=None, open_orders=None):
    calls: List[str] = []

    def recording(credentials, metadata, *, side, order_type, requested_volume, requested_price, **kw):
        calls.append(f"{requested_price}|{requested_volume}|{side}")
        return submit(len(calls), requested_price, requested_volume)

    with mock.patch.object(ray, "_submit_order", side_effect=recording), \
            mock.patch.object(ray, "_fetch_open_orders",
                              return_value=(open_orders if open_orders is not None else [])):
        resp = ray._execute_ladder(_request(count, progress))
    return calls, resp


def _ok(n, price, size):
    return {"exchange_order_id": n, "price": str(price), "size": str(size)}


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
        "ladder": repr(resp.ladder),
    }


def _pair(count: int, submit, *, raising: bool = False, open_orders=None):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count, submit, open_orders=open_orders)
    on_c, on = _run(count, submit, progress=explode if raising else capture, open_orders=open_orders)
    assert on_c == off_c, "per-child submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_sequential_success_invariant():
    frames, calls, resp = _pair(5, _ok)
    assert len(calls) == 5
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 5
    assert frames[-1]["status"] == "complete"
    assert all(f["submission_mode"] == "sequential" for f in frames)


def test_child_failure_stops_and_still_emits_final_frame():
    def submit(n, price, size):
        if n == 3:
            raise RuntimeError("venue rejected")
        return _ok(n, price, size)

    frames, calls, resp = _pair(5, submit)
    # Raydium stops the ladder on the first child failure (existing behaviour).
    assert len(calls) == 3
    assert not resp.success
    assert frames[-1]["status"] == "complete"


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(5, _ok, raising=True)
    assert len(calls) == 5
