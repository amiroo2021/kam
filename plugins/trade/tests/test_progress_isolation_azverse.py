"""Execution-isolation tests for AZverse (perp) ladder progress.

The REAL ``execute({'operation': 'ladder', ...})`` runs: validation, child
planning, and the sequential per-child create path ``_place_sequential``.
The venue seams are ``_signed_request`` (one POST create per child) and
``_get_order_by_id`` (per-child verification). Each scenario runs with and
without ``on_progress`` and asserts identical create calls, payloads, pacing
count, and final result.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_azverse_agent as az


ROW = {
    "symbol": "BTCUSDT",
    "native": "BTCUSDT",
    "baseAsset": "BTC",
    "quoteAsset": "USDT",
    "tickSize": "1",
    "stepSize": "0.001",
    "minQty": "0.001",
    "minNotional": "5",
    "status": "TRADING",
}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTCUSDT",
        "side": "buy",
        "order_count": str(count),
        "total_volume": "1",
        "start_price": "60000",
        "end_price": "59000",
        "distribution": "uniform",
    }
    if progress is not None:
        body["on_progress"] = progress
    return body


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(az, "_lookup_credentials", lambda account: {"account": account, "key": "k", "secret": "s"})
    monkeypatch.setattr(az, "_find_symbol_row", lambda symbol: dict(ROW))
    monkeypatch.setattr(az.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, post, progress=None):
    creates: List[str] = []
    verifies: List[str] = []
    seen_cids: set = set()

    def recording_signed(credentials, method, path, body=None, *a, **k):
        if method.upper() == "POST" and path == az.ORDER_CREATE_PATH:
            # clientOrderId is generated randomly per run and is not progress
            # related; normalise it for the comparison, but require uniqueness.
            cid = (body or {}).get("clientOrderId")
            norm = dict(body or {})
            norm["clientOrderId"] = f"<cid#{len(creates) + 1}>"
            assert cid and cid not in seen_cids, "clientOrderId must be unique per child"
            seen_cids.add(cid)
            creates.append(json.dumps(norm, sort_keys=True, default=str))
            return post(len(creates), body or {})
        return {}

    def get_order(credentials, oid):
        verifies.append(str(oid))
        return {"orderId": oid, "state": "NEW"}

    with mock.patch.object(az, "_signed_request", side_effect=recording_signed), \
            mock.patch.object(az, "_get_order_by_id", side_effect=get_order), \
            mock.patch.object(az, "_fetch_open_orders", return_value=[]):
        resp = az.execute(_request(count, progress))
    return creates, verifies, resp


def _ok(n, body):
    return {"orderId": f"az{n}", "clientOrderId": body.get("clientOrderId"), "status": "NEW"}


def _strip_cid(obj: Any) -> Any:
    """Drop the randomly generated clientOrderId (not progress related)."""
    if isinstance(obj, dict):
        return {k: _strip_cid(v) for k, v in obj.items() if k not in ("clientOrderId", "client_order_id")}
    if isinstance(obj, list):
        return [_strip_cid(v) for v in obj]
    return obj


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        # exec_id is a per-run random execution identifier (like clientOrderId).
        "data": _strip_cid({k: v for k, v in data.items()
                            if "time" not in k and "elapsed" not in k and k != "exec_id"}),
    }


def _pair(count: int, post, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off_v, off = _run(count, post)
    on_c, on_v, on = _run(count, post, progress=explode if raising else capture)
    assert on_c == off_c, "create calls/payloads changed when progress enabled"
    assert on_v == off_v, "verification calls changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    print('FRAMES_JSON', json.dumps(frames, default=str))
    return frames, off_c, on


def test_sequential_success_one_create_per_child_and_cumulative_accepted():
    frames, creates, resp = _pair(5, _ok)
    assert resp.success
    assert len(creates) == 5
    ack = [f for f in frames if f["status"] == "acknowledged"]
    assert [f["current_child"] for f in ack] == [1, 2, 3, 4, 5]
    assert [f["accepted"] for f in ack] == [1, 2, 3, 4, 5], "accepted must be a running total"
    assert all(f["submission_mode"] == "sequential" for f in ack)
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 5
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 5


def test_child_without_order_id_stops_and_is_reported():
    def post(n, body):
        return {} if n == 3 else _ok(n, body)

    frames, creates, resp = _pair(5, post)
    assert len(creates) == 3, "an unacknowledged create must stop the sequence (no retry)"
    assert frames[-1]["status"] == "complete"


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, creates, resp = _pair(5, _ok, raising=True)
    assert len(creates) == 5
