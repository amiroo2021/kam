"""Execution-isolation tests for Bulk ladder progress.

The REAL ``_ladder`` runs (validation, chunk planning, per-batch result
bookkeeping and result construction). The venue seam is
``_submit_order_with_retries`` (one call per chunk of LADDER_BATCH_SIZE
actions). Market lookup and child planning are fixed. Each scenario runs with
and without ``on_progress`` and asserts identical batch submissions (count,
order, action payloads) and an identical final result.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_bulk_agent as bulk


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTC-USD",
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
    monkeypatch.setattr(bulk, "_find_market", lambda credentials, requested: {"symbol": "BTC-USD"})
    monkeypatch.setattr(bulk, "_ladder_children",
                        lambda request, row: [(Decimal("60000") - i, Decimal("0.1")) for i in range(int(request["order_count"]))])
    monkeypatch.setattr(bulk.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, submit, progress=None):
    calls: List[str] = []

    def recording(credentials, actions, *, max_retries, base_sleep, label, batch_index):
        calls.append(json.dumps(actions, sort_keys=True, default=str))
        return submit(batch_index, actions)

    with mock.patch.object(bulk, "_submit_order_with_retries", side_effect=recording):
        resp = bulk._ladder({"account": "amiroo", "key": "k"}, "amiroo", _request(count, progress))
    return calls, resp


def _ok(n, actions):
    return {"status": "ok", "orderIds": [f"b{n}-{i}" for i in range(len(actions))]}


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
    assert on_c == off_c, "batch submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_chunked_success_invariant():
    frames, calls, resp = _pair(25, _ok)
    assert resp.success, resp.error
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 25
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 25
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_failed_batch_is_reported_identically():
    def submit(n, actions):
        if n == 1:
            return {"status": "error", "msg": "rejected"}
        return _ok(n, actions)

    frames, calls, resp = _pair(25, submit)
    assert not resp.success or resp.ladder.partial


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(25, _ok, raising=True)
    assert len(calls) >= 1
