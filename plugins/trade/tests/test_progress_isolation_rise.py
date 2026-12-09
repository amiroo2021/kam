"""Execution-isolation tests for Rise ladder progress.

The REAL ``_execute_ladder`` runs: request validation, sequential child loop
control flow, failure handling and result construction. Venue seams:
``_submit_rise_limit_order`` (one call per child) and
``_verify_rise_ladder_submission`` (post-submission check). Market lookup is
replaced with a fixed market. Each scenario runs with and without
``on_progress`` and asserts identical child submissions, call counts and
final results.
"""
from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_rise_agent as rise


MARKET = {"market_id": "1", "symbol": "BTC-PERP", "step_price": Decimal("1"), "step_size": Decimal("0.001")}


def _children(count: int) -> List[Dict[str, Any]]:
    return [
        {"size": Decimal("0.2"), "price": Decimal(60000 - i)}
        for i in range(count)
    ]


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTC-PERP",
        "side": "buy",
        "distribution": "uniform",
        "order_count": str(count),
        "total_volume": str(Decimal("0.2") * count),
        "start_price": "60000",
        "end_price": str(60000 - count),
    }
    if progress is not None:
        body["on_progress"] = progress
    return body


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(rise, "_lookup_credentials", lambda account: ("0x" + "5" * 40, "0x" + "6" * 64))
    monkeypatch.setattr(rise, "_fetch_markets_payload", lambda: {})
    monkeypatch.setattr(rise, "_market_cache", lambda payload, extra: {})
    monkeypatch.setattr(rise, "_resolve_market_by_symbol", lambda symbol, cache: dict(MARKET))
    monkeypatch.setattr(rise.time, "sleep", lambda *_a, **_k: None)


def _ok_response(n: int, kw: Dict[str, Any]):
    oid = f"r{n}"
    resp = SimpleNamespace(success=True, error=None, order=SimpleNamespace(exchange_order_id=oid))
    payload = {"order_id": oid, "price": str(kw["requested_price"]), "size": str(kw["requested_volume"])}
    return resp, payload, Decimal(str(kw["requested_volume"])), Decimal(str(kw["requested_price"]))


def _run(count: int, submit, progress=None):
    calls: List[str] = []

    def recording(**kw):
        calls.append(json.dumps({"price": str(kw["requested_price"]), "size": str(kw["requested_volume"]),
                                 "side": kw["requested_side"], "tif": kw["requested_tif"]}, sort_keys=True))
        return submit(len(calls), kw)

    def verify(**kw):
        return True, list(kw["expected_payloads"] and [p.get("response_order_id") or p.get("order_id")
                                                       for p in kw["expected_payloads"]]), []

    def build(**kw):
        # Real return shape: (children, planned_submitted_volume, omitted_below_minimum)
        kids = _children(count)
        return kids, sum((c["size"] for c in kids), Decimal("0")), 0

    with mock.patch.object(rise, "_build_rise_ladder_children", side_effect=build), \
            mock.patch.object(rise, "_submit_rise_limit_order", side_effect=recording), \
            mock.patch.object(rise, "_verify_rise_ladder_submission", side_effect=verify):
        resp = rise._execute_ladder("amiroo", _request(count, progress))
    return calls, resp


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
    }


def _pair(count: int, submit, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count, submit)
    on_c, on = _run(count, submit, progress=explode if raising else capture)
    assert on_c == off_c, "child submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    print('FRAMES_JSON', json.dumps(frames, default=str))
    return frames, off_c, on


def test_sequential_success_frames_and_running_volume():
    frames, calls, resp = _pair(4, _ok_response)
    assert resp.success, resp.error
    assert len(calls) == 4
    ack = [f for f in frames if f["status"] == "acknowledged"]
    assert [f["current_child"] for f in ack] == [1, 2, 3, 4]
    assert [f["accepted"] for f in ack] == [1, 2, 3, 4]
    vols = [Decimal(f["accepted_volume"]) for f in ack]
    assert vols == sorted(vols) and vols[-1] == Decimal("0.8")
    assert all(f["submission_mode"] == "sequential" for f in ack)
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 4
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 4


def test_child_failure_stops_loop_and_reports_rejected():
    def submit(n, kw):
        if n == 3:
            return (SimpleNamespace(success=False, order=None,
                                    error=SimpleNamespace(code="RISE_REJECTED", message="rejected")),
                    {}, Decimal("0"), Decimal("0"))
        return _ok_response(n, kw)

    frames, calls, resp = _pair(5, submit)
    assert len(calls) == 3, "a failed child must stop the ladder (no retry)"
    assert not resp.success
    assert any(f.get("rejected") == 1 for f in frames), frames
    assert frames[-1]["status"] == "complete"


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(4, _ok_response, raising=True)
    assert len(calls) == 4
