"""Execution-isolation tests for Perpl ladder progress.

The REAL ``_ladder`` runs (validation, market matching, price/size planning,
frame construction, the single websocket submission, bookkeeping and result
construction). The venue seam is ``_ws_send_orders`` (exactly one call for the
whole ladder). Each scenario runs with and without ``on_progress`` and asserts
an identical frame payload and identical final result.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_perpl_agent as perpl


MATCHED = {
    "id": 1,
    "name": "BTC-USD",
    "price_decimals": 1,
    "size_decimals": 3,
    "order_ttl_blocks": 20,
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


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(perpl, "_credentials",
                        lambda account: {"account": account, "api_url": "https://x", "key": "k"})
    monkeypatch.setattr(perpl, "_markets_index", lambda url: {})
    monkeypatch.setattr(perpl, "_match_market", lambda symbol, markets: dict(MATCHED))
    monkeypatch.setattr(perpl.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, send, progress=None):
    calls: List[str] = []

    def recording(creds, frames, **kw):
        calls.append(json.dumps(frames, sort_keys=True, default=str))
        return send(len(calls), frames)

    with mock.patch.object(perpl, "_ws_send_orders", side_effect=recording):
        resp = perpl._ladder(_request(count, progress))
    return calls, resp


def _ok(n, frames):
    return {"accepted_orders": [{"oid": f"p{i}"} for i in range(len(frames))],
            "rejected": [], "error": None}


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
        "ladder": repr(resp.ladder),
    }


def _pair(count: int, send, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count, send)
    on_c, on = _run(count, send, progress=explode if raising else capture)
    assert on_c == off_c, "frame submission changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_single_ws_submission_invariant():
    frames, calls, resp = _pair(5, _ok)
    assert len(calls) == 1, "Perpl submits the whole ladder in one WS call"
    assert resp.success, resp.error
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 5
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 5
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_all_rejected_is_reported_identically():
    def send(n, frames):
        return {"accepted_orders": [], "rejected": [{"oid": f"r{i}"} for i in range(len(frames))], "error": None}

    frames, calls, resp = _pair(5, send)
    assert len(calls) == 1
    assert frames[-1]["status"] == "complete"


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(5, _ok, raising=True)
    assert len(calls) == 1
