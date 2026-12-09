"""Execution-isolation tests for Vestmarkets ladder progress.

The REAL ``_ladder`` runs: credentials, catalog resolution, price/size
planning, nonce allocation and per-child loop control flow. Venue seams:
``_fetch_catalog``, ``_fetch_next_nonce``, ``_submit_new_order`` (one POST per
child), ``_verify_order_status`` (per successful child). The clock and
nonce allocator are deterministic. Each scenario runs with and without
``on_progress`` and asserts identical POST payloads, call counts and results.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_vestmarkets_agent as vest
from plugins.trade import canonical as _canonical

_RealCanonicalLadderResult = _canonical.CanonicalLadderResult


def _permissive_result(**kw):
    """Accept the ``child_diagnostics`` kwarg the Vest ladder passes.

    PRE-EXISTING DEFECT (origin/main and production baseline 8d3acbf): the
    real CanonicalLadderResult no longer defines ``child_diagnostics``, so
    the Vest ladder raises TypeError AFTER submitting child orders. The
    isolation tests use this shim so the loop itself can be exercised; the
    pin test below uses the real class.
    """
    kw.pop("child_diagnostics", None)
    return _RealCanonicalLadderResult(**kw)


ROW = {
    "symbol": "BTC-PERP",
    "name": "BTC-PERP",
    "priceIncrement": "1",
    "sizeIncrement": "0.001",
    "price_decimals": 0,
    "size_decimals": 3,
    "minSize": "0.001",
    "minNotional": "5",
    "status": "TRADING",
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
    monkeypatch.setattr(vest, "_lookup_credentials", lambda account: {
        "account": account, "public_key": "pk", "signing_key": "0x" + "3" * 64,
        "sign_private_key": "0x" + "3" * 64, "primary_address": "0x" + "4" * 40,
        "api_key": "k", "api_secret": "s",
    })
    monkeypatch.setattr(vest, "_normalize_signing_key", lambda value: value)
    monkeypatch.setattr(vest, "_fetch_catalog", lambda credentials: [dict(ROW)])
    monkeypatch.setattr(vest, "_vest_resolve_symbol", lambda requested, catalog: [dict(ROW)])
    monkeypatch.setattr(vest, "_vest_price_increment_from_row", lambda row: Decimal("1"))
    monkeypatch.setattr(vest, "_fetch_next_nonce", lambda credentials: 1000)
    monkeypatch.setattr(vest, "_now_ms", lambda: 1_700_000_000_000)
    monkeypatch.setattr(vest.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(vest, "CanonicalLadderResult", _permissive_result)


def _run(count: int, submit, progress=None):
    posts: List[str] = []
    verifies: List[str] = []
    nonce = {"n": 1000}

    def allocate(credentials, *, now_ms=None):
        nonce["n"] += 1
        return nonce["n"]

    def build(**kw):
        # Envelope shape the ladder reads (order.time / order.nonce / order.limitPrice).
        price = kw.get("limit_price", kw.get("price", kw.get("limitPrice", "")))
        return {
            "order": {"time": 1_700_000_000_000, "nonce": int(kw.get("nonce", 0) or 0),
                      "limitPrice": str(price)},
            "signature": "sig",
            "kwargs": {k: str(v) for k, v in kw.items()},
        }

    def recording_submit(credentials, payload):
        posts.append(json.dumps(payload, sort_keys=True, default=str))
        return submit(len(posts), payload)

    def verify(credentials, order_id, **kw):
        verifies.append(str(order_id))
        return True, {}

    with mock.patch.object(vest, "_allocate_nonce", side_effect=allocate), \
            mock.patch.object(vest, "_build_new_order_payload", side_effect=build), \
            mock.patch.object(vest, "_submit_new_order", side_effect=recording_submit), \
            mock.patch.object(vest, "_verify_order_status", side_effect=verify):
        resp = vest._ladder("amiroo", _request(count, progress))
    return posts, verifies, resp


def _ok(n, payload):
    return {"id": f"0x{n:064x}", "status": "NEW"}


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
    }


def _pair(count: int, submit_factory, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_p, off_v, off = _run(count, submit_factory())
    on_p, on_v, on = _run(count, submit_factory(), progress=explode if raising else capture)
    assert on_p == off_p, "POST payloads/call sequence changed when progress enabled"
    assert on_v == off_v, "verification calls changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    print('FRAMES_JSON', json.dumps(frames, default=str))
    return frames, off_p, on


def test_sequential_success_frames_and_running_totals():
    frames, posts, resp = _pair(4, lambda: _ok)
    assert resp.success, resp.error
    assert len(posts) == 4
    ack = [f for f in frames if f["status"] == "acknowledged"]
    assert [f["current_child"] for f in ack] == [1, 2, 3, 4]
    assert [f["accepted"] for f in ack] == [1, 2, 3, 4]
    assert all(f["submission_mode"] == "sequential" for f in ack)
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 4
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 4


def test_rejected_child_is_counted_and_loop_continues_as_before():
    def factory():
        def submit(n, payload):
            if n == 2:
                raise vest.VestHTTPError(status=400, path="/orders", body='{"code":1023,"message":"stale"}')
            return _ok(n, payload)
        return submit

    frames, posts, resp = _pair(4, factory)
    assert len(posts) == 4, "rejections keep the existing per-child loop behaviour"
    rejected = [f for f in frames if f.get("rejected", 0) >= 1]
    assert rejected, frames
    assert frames[-1]["status"] == "complete"


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, posts, resp = _pair(4, lambda: _ok, raising=True)
    assert len(posts) == 4


def test_pinned_preexisting_child_diagnostics_typeerror_identical_with_and_without_progress(monkeypatch):
    """Pins the pre-existing Vest defect with the REAL result class.

    Orders are submitted, then CanonicalLadderResult(child_diagnostics=...)
    raises TypeError. Progress on/off must produce the same posts and the
    same exception. This documents the defect; it does not fix it.
    """
    monkeypatch.setattr(vest, "CanonicalLadderResult", _RealCanonicalLadderResult)

    def run(progress):
        posts: List[str] = []
        try:
            _run_raw(2, progress, posts)
            outcome = ("returned",)
        except TypeError as exc:
            outcome = ("TypeError", "child_diagnostics" in str(exc))
        return posts, outcome

    off = run(None)
    on = run(lambda p: None)
    assert on == off
    assert off[1] == ("TypeError", True), off


def _run_raw(count, progress, posts):
    nonce = {"n": 1000}

    def allocate(credentials, *, now_ms=None):
        nonce["n"] += 1
        return nonce["n"]

    def build(**kw):
        return {"order": {"time": 1_700_000_000_000, "nonce": int(kw.get("nonce", 0) or 0),
                          "limitPrice": str(kw.get("limit_price", kw.get("price", "")))},
                "signature": "sig"}

    def submit(credentials, payload):
        posts.append(json.dumps(payload, sort_keys=True, default=str))
        return _ok(len(posts), payload)

    with mock.patch.object(vest, "_allocate_nonce", side_effect=allocate), \
            mock.patch.object(vest, "_build_new_order_payload", side_effect=build), \
            mock.patch.object(vest, "_submit_new_order", side_effect=submit), \
            mock.patch.object(vest, "_verify_order_status", return_value=(True, {})):
        vest._ladder("amiroo", _request(count, progress))
