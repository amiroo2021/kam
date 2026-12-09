"""Execution-isolation tests for Hibachi ladder progress.

The REAL ``_ladder`` runs (validation, child reconciliation, the single batch
submission, response parsing, bookkeeping and result construction). The venue
seam is ``_submit_order_batch`` (exactly one call for the whole ladder).
Instrument resolution and child planning are fixed. Each scenario runs with
and without ``on_progress`` and asserts an identical submission payload and
identical final result.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_hibachi_agent as hib


DESCRIPTOR = {
    "symbol": "BTC-USD",
    "market_id": "1",
    "step_size": Decimal("0.001"),
    "tick_size": Decimal("0.01"),
    "min_order_size": Decimal("0.001"),
    "min_notional": Decimal("10"),
}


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


def _child_requests(count: int) -> List[Dict[str, Any]]:
    return [{"price": str(Decimal("60000") - i), "quantity": "0.1", "client_id": f"c{i}"} for i in range(count)]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(hib, "_lookup_credentials",
                        lambda account: {"account": account, "api_key": "k", "private_key": "p"})
    monkeypatch.setattr(hib, "_MarketCache", mock.MagicMock(get=lambda: {}))
    monkeypatch.setattr(hib, "_resolve_canonical_instrument", lambda symbol, payload=None: dict(DESCRIPTOR))
    monkeypatch.setattr(hib, "_build_hibachi_ladder_order_requests",
                        lambda **kw: (_child_requests(int(kw["order_count"])), Decimal("1")))
    monkeypatch.setattr(hib, "_reconcile_hibachi_ladder_children",
                        lambda requests, **kw: (list(requests), 0, None))
    monkeypatch.setattr(hib, "_build_hibachi_ladder_payload", lambda **kw: {"orders": list(kw["order_requests"])})
    monkeypatch.setattr(hib, "_canonical_symbol_from_request", lambda symbol: "BTC-USD")
    monkeypatch.setattr(hib, "_verify_submitted_order", lambda *a, **k: True)
    monkeypatch.setattr(hib.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, submit, progress=None):
    calls: List[str] = []

    def recording(credentials, payload):
        calls.append(json.dumps(payload, sort_keys=True, default=str))
        return submit(len(calls), payload)

    with mock.patch.object(hib, "_submit_order_batch", side_effect=recording):
        resp = hib._ladder("amiroo", _request(count, progress))
    return calls, resp


def _ok(n, payload):
    kids = payload.get("orders", [])
    return {"orders": [{"orderId": 9000 + i, "status": "NEW"} for i in range(len(kids))]}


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
    assert on_c == off_c, "batch submission changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_single_batch_success_invariant():
    frames, calls, resp = _pair(5, _ok)
    assert len(calls) == 1, "Hibachi submits the whole ladder in one call"
    assert resp.success, resp.error
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 5
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 5
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_submission_failure_reports_complete_with_zero_placed():
    def submit(n, payload):
        raise RuntimeError("venue down")

    frames, calls, resp = _pair(5, submit)
    assert len(calls) == 1
    assert not resp.success
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 0


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(5, _ok, raising=True)
    assert len(calls) == 1
