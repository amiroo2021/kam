"""Execution-isolation tests for Arcus ladder progress.

The REAL ``_execute_ladder`` runs (validation, notional filtering, chunking,
result construction). The venue seam is ``_submit_arcus_ladder_batch`` (one
call per chunk of ≤ _ARCUS_BATCH_SIZE children). Market metadata and
credentials are fixed. Each scenario runs with and without ``on_progress``
and asserts identical chunk submissions (count, order, payload sizes) and an
identical final result.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_arcus_agent as arcus


MARKET = {
    "market_id": 1,
    "tick_size": Decimal("0.01"),
    "step_size": Decimal("0.001"),
    "size_precision": 3,
    "price_precision": 2,
    "min_notional": Decimal("10"),
}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTC-PERP",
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
    monkeypatch.setattr(arcus, "_lookup_credentials", lambda account: {"account": account, "key": "k"})
    monkeypatch.setattr(arcus, "_resolve_market", lambda symbol: dict(MARKET))
    monkeypatch.setattr(arcus.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, submit, progress=None):
    calls: List[int] = []

    def recording(credentials, chunk, *a, **k):
        calls.append(len(chunk))
        return submit(len(calls), chunk)

    with mock.patch.object(arcus, "_submit_arcus_ladder_batch", side_effect=recording):
        resp = arcus._execute_ladder(_request(count, progress))
    return calls, resp


def _ok(n, chunk):
    return {"responses": [{"orderId": 1000 + i} for i in range(len(chunk))]}


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
        "ladder": repr(resp.ladder),
    }


def _pair(count: int, submit, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count, submit)
    on_c, on = _run(count, submit, progress=explode if raising else capture)
    assert on_c == off_c, "chunk submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_chunked_success_invariant():
    frames, calls, resp = _pair(25, _ok)
    assert resp.success, resp.error
    assert sum(calls) >= 20
    assert frames[0]["status"] == "submitting"
    assert frames[-1]["status"] == "complete"
    assert all(f["submission_mode"] == "batch" for f in frames)
    assert frames[-1]["placed"] == frames[-1]["total"]


def test_batch_rejection_is_reported_identically():
    def submit(n, chunk):
        if n == 2:
            return {"responses": [{"error": "REJECTED"}] * len(chunk)}
        return _ok(n, chunk)

    frames, calls, resp = _pair(25, submit)
    assert any(f.get("rejected", 0) > 0 for f in frames) or resp.ladder.partial


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(25, _ok, raising=True)
    assert sum(calls) >= 20
