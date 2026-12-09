"""Execution-isolation tests for Phemex ladder progress.

The REAL ``_ladder`` runs (validation, price/size planning, the sequential
per-child loop, bookkeeping, verification and result construction). The venue
seam is ``_place_limit_child`` (one call per child). Each scenario runs with
and without ``on_progress`` and asserts identical per-child submissions and an
identical final result.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_phemex_agent as phemex


META = {"tick_size": Decimal("0.1"), "qty_step": Decimal("0.001"), "min_qty": Decimal("0.001")}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTCUSD",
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


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(phemex, "_lookup_credentials", lambda account: {"account": account, "id": "1", "secret": "s"})
    monkeypatch.setattr(phemex, "_resolve_native_symbol", lambda credentials, symbol: ("BTCUSD", dict(META)))
    monkeypatch.setattr(phemex.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, place, progress=None, active=None):
    calls: List[str] = []

    def recording(credentials, *, native, side_in, price, size, meta):
        calls.append(f"{price}|{size}")
        return place(len(calls), price, size)

    with mock.patch.object(phemex, "_place_limit_child", side_effect=recording), \
            mock.patch.object(phemex, "_fetch_active_orders_for_symbol",
                              return_value=(active if active is not None else [{"orderID": f"p{i}"} for i in range(1, count + 1)])):
        resp = phemex._ladder("amiroo", _request(count, progress))
    return calls, resp


def _ok(n, price, size):
    return {"ok": True, "order_id": f"p{n}", "price": price, "size": size, "error": None}


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
        "ladder": repr(resp.ladder),
    }


def _pair(count: int, place, *, raising: bool = False, active=None):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count, place, active=active)
    on_c, on = _run(count, place, progress=explode if raising else capture, active=active)
    assert on_c == off_c, "per-child submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_sequential_success_invariant():
    frames, calls, resp = _pair(4, _ok)
    assert len(calls) == 4
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 4
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 4
    assert all(f["submission_mode"] == "sequential" for f in frames)


def test_child_failure_is_reported_identically():
    def place(n, price, size):
        if n == 2:
            return {"ok": False, "order_id": None, "price": price, "size": size, "error": "rejected"}
        return _ok(n, price, size)

    frames, calls, resp = _pair(4, place)
    assert len(calls) == 4, "Phemex continues the ladder after a child failure"
    assert resp.ladder.partial


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(4, _ok, raising=True)
    assert len(calls) == 4
