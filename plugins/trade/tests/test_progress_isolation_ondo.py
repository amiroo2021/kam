"""Execution-isolation tests for OndoPerps ladder progress.

The REAL ``_ladder`` runs: validation, price/size planning, chunking into
``_LADDER_MAX_BATCH`` batches, and result construction. The venue seam is
``_signed_post`` (one call per ``/v1/perps/orders/batch`` chunk). The post-
submission snapshot verification is replaced with a fixed result in BOTH runs
so that it cannot differ between them. Each scenario runs with and without
``on_progress`` and asserts identical batch submissions and results.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_ondoperps_agent as ondo


METADATA = {
    "market": {"symbol": "BTC-PERP", "id": "btc-perp", "name": "BTC-PERP"},
    "base_increment": Decimal("0.001"),
    "quote_increment": Decimal("1"),
}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTC-PERP",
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
    monkeypatch.setattr(ondo, "_lookup_credentials", lambda account: {"account": account, "key": "k"})
    monkeypatch.setattr(ondo, "_resolve_market_metadata", lambda credentials, symbol: (dict(METADATA), None))
    monkeypatch.setattr(ondo.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, post, progress=None):
    calls: List[Dict[str, Any]] = []

    def recording_post(credentials, path, body, *a, **k):
        calls.append({"path": path, "orders": json.dumps(body.get("orders", []), sort_keys=True, default=str)})
        return post(body)

    with mock.patch.object(ondo, "_signed_post", side_effect=recording_post), \
            mock.patch.object(ondo, "_verify_snapshot_with_backoff", return_value=True):
        resp = ondo._ladder("amiroo", _request(count, progress))
    return calls, resp


def _added(body):
    return {"addedOrders": [{"orderId": str(1000 + i)} for i, _ in enumerate(body["orders"])],
            "failedOrders": []}


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
    }


def _pair(count: int, post_factory, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_calls, off = _run(count, post_factory())
    on_calls, on = _run(count, post_factory(), progress=explode if raising else capture)
    assert on_calls == off_calls, "batch submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    print('FRAMES_JSON', json.dumps(frames, default=str))
    return frames, off_calls, on


def test_chunked_success_invariant_and_per_batch_frames():
    frames, calls, resp = _pair(45, lambda: _added)
    assert resp.success
    sizes = [len(json.loads(c["orders"])) for c in calls]
    assert sizes == [20, 20, 5], sizes
    assert frames[0]["status"] == "submitting" and frames[0]["placed"] == 0 and frames[0]["total"] == 45
    ack = [f for f in frames if f["status"] == "acknowledged"]
    assert [f["current_batch"] for f in ack] == [1, 2, 3]
    assert [f["placed"] for f in ack] == [20, 40, 45]
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 45
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_failed_chunk_stops_without_retry_and_reports_unknown():
    # A transport/unknown failure on chunk 2 stops the ladder with no retry.
    # (The OndoHTTPError branch reads ``exc.code``, which the class does not
    # define; that is a pre-existing defect, pinned separately below.)
    def post_factory():
        state = {"n": 0}

        def post(body):
            state["n"] += 1
            if state["n"] == 2:
                raise ConnectionError("socket reset")
            return _added(body)

        return post

    frames, calls, resp = _pair(45, post_factory)
    assert len(calls) == 2, "failed chunk must stop the ladder without retry"
    assert any(f["status"] == "unknown" and f["unknown"] == 20 for f in frames), frames
    assert frames[-1]["status"] == "complete"


def test_preexisting_http_error_branch_reads_missing_exc_code_identically():
    # Pins the pre-existing behaviour on origin/main: OndoHTTPError has no
    # ``code`` attribute, so the handler raises AttributeError. Progress on/off
    # must behave identically (no frame can mask it).
    def post_factory():
        state = {"n": 0}

        def post(body):
            state["n"] += 1
            if state["n"] == 2:
                raise ondo.OndoHTTPError(status=400, path="/v1/perps/orders/batch", body="bad")
            return _added(body)

        return post

    def run(progress):
        calls: List[Dict[str, Any]] = []
        post = post_factory()

        def recording(credentials, path, body, *a, **k):
            calls.append(len(body.get("orders", [])))
            return post(body)

        with mock.patch.object(ondo, "_signed_post", side_effect=recording), \
                mock.patch.object(ondo, "_verify_snapshot_with_backoff", return_value=True):
            try:
                resp = ondo._ladder("amiroo", _request(45, progress))
                outcome = ("returned", bool(resp.success))
            except AttributeError as exc:
                outcome = ("AttributeError", str(exc))
        return calls, outcome

    off = run(None)
    on = run(lambda p: None)
    assert on == off


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(45, lambda: _added, raising=True)
    assert len(calls) == 3

