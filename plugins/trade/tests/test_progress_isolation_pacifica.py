"""Execution-isolation tests for Pacifica ladder progress (batch path).

The REAL ``_execute_ladder`` runs. The venue seam is ``_ladder_submit_batch``
(one call per chunk). Reconciliation is replaced with a confirming stub in
BOTH runs so it cannot differ. Each scenario runs with and without
``on_progress`` and asserts identical batch submissions and results.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_pacifica_agent as pac


MARKET = {"tick_size": "0.1", "lot_size": "0.001"}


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
        "submission_mode": "batch",
        "batch_size": "5",
        "batch_interval_seconds": "5",
    }
    if progress is not None:
        body["on_progress"] = progress
    return body


def _children(count: int) -> List[Dict[str, Any]]:
    return [{"price": Decimal("60000") - i, "size": Decimal("0.1"),
             "client_order_id": f"c{i}"} for i in range(count)]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(pac, "_lookup_credentials", lambda account: {"account": account, "key": "k"})
    monkeypatch.setattr(pac, "_get_market_info", lambda symbol: dict(MARKET))
    monkeypatch.setattr(pac, "_ladder_build_children",
                        lambda **kw: (_children(int(kw["order_count"])), Decimal("1"), 0, int(kw["order_count"])))
    monkeypatch.setattr(pac, "_ladder_verify_children", lambda creds, ids: (set(ids), []))
    monkeypatch.setattr(pac.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, submit, progress=None):
    calls: List[int] = []

    def recording(creds, chunk, start):
        calls.append(len(chunk))
        return submit(len(calls), chunk, start)

    with mock.patch.object(pac, "_ladder_submit_batch", side_effect=recording):
        resp = pac._execute_ladder("amiroo", _request(count, progress))
    return calls, resp


def _ok(n, chunk, start):
    rows = [{
        "submitted": 1, "accepted": 1, "ok": True, "outcome": "accepted",
        "client_order_id": child["client_order_id"], "exchange_order_id": 8000 + start + i,
        "price": child["price"], "size": child["size"], "index": start + i,
    } for i, child in enumerate(chunk)]
    return rows, False, False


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


def test_batch_success_invariant():
    frames, calls, resp = _pair(12, _ok)
    assert calls == [5, 5, 2], calls
    assert frames[0]["status"] == "building" and frames[0]["total"] == 12
    assert any(f["status"] == "submitting" for f in frames)
    assert all(f["submission_mode"] == "batch" for f in frames if f.get("submission_mode"))


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(12, _ok, raising=True)
    assert calls == [5, 5, 2]
