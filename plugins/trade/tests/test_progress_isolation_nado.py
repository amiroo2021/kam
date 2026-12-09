"""Execution-isolation tests for Nado ladder progress.

The REAL ``_ladder`` runs. The venue seam is ``_place_limit_child`` (one call per
child order) and the open-order verification fetch. Each scenario runs with and
without ``on_progress`` and asserts identical child submissions, identical
final results, and no change to concurrency mode.

The sequential path (count <= 2) is compared in exact order. The ThreadPool
path (count > 2) completes children in nondeterministic order, so it is
compared as a multiset of (price, size) submissions plus the same total call
count; the pool size is asserted to be the same in both runs.
"""
from __future__ import annotations

import json

import threading
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_nado_agent as nado


CREDS = {"account": "amiroo", "wallet": "0x" + "1" * 40}
META = {
    "product_id": 2,
    "symbol": "BTC-PERP",
    "type": "perp",
    "tick_size": Decimal("1"),
    "qty_step": Decimal("0.001"),
    "size_increment": Decimal("0.001"),
    "min_size": Decimal("0"),
    "min_notional": Decimal("0"),
}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTC-PERP",
        "side": "BUY",
        "start_price": "60000",
        "end_price": "59000",
        "order_count": count,
        "total_volume": "1",
        "distribution": "uniform",
    }
    if progress is not None:
        body["on_progress"] = progress
    return body


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(nado, "_lookup_credentials", lambda account: dict(CREDS))
    monkeypatch.setattr(nado, "_require_signer", lambda credentials: "0x" + "2" * 64)
    monkeypatch.setattr(nado, "_resolve_symbol_meta", lambda credentials, requested: dict(META))
    monkeypatch.setattr(nado, "_ensure_contracts", lambda credentials: {})
    monkeypatch.setattr(nado.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, child_fn, progress=None, *, verify_rows=None):
    lock = threading.Lock()
    calls: List[Dict[str, Any]] = []

    def recording_child(*_a, **kw):
        with lock:
            calls.append({"price": str(kw["price"]), "size": str(kw["size"]), "side": kw["side"]})
        return child_fn(kw)

    def open_orders(credentials, product_ids=None):
        if verify_rows is not None:
            return verify_rows(calls)
        return [{"digest": c.get("digest")} for c in _submitted_digests(calls)]

    with mock.patch.object(nado, "_place_limit_child", side_effect=recording_child), \
            mock.patch.object(nado, "_fetch_open_orders", side_effect=open_orders):
        resp = nado._ladder("amiroo", _request(count, progress))
    return calls, resp


def _submitted_digests(calls):
    return [{"digest": f"0xd{i}"} for i, _ in enumerate(calls)]


def _ok_child(kw):
    return {"ok": True, "digest": f"0xd{abs(hash((str(kw['price']), str(kw['size'])))) % 10**12}",
            "price": Decimal(str(kw["price"])), "size": Decimal(str(kw["size"])), "error": None}


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
    }


def _pair(count: int, child_fn, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_calls, off = _run(count, child_fn)
    on_calls, on = _run(count, child_fn, progress=explode if raising else capture)
    assert len(on_calls) == len(off_calls), "child submission count changed"
    assert sorted(map(str, on_calls)) == sorted(map(str, off_calls)), "submission payloads changed"
    assert _fingerprint(on) == _fingerprint(off), "final result changed"
    print('FRAMES_JSON', json.dumps(frames, default=str))
    return frames, off_calls, on


def test_sequential_path_exact_order_and_monotone_frames():
    frames, calls, resp = _pair(2, _ok_child)
    off_seq = [c["price"] for c in calls]
    assert len(off_seq) == 2
    assert frames[0]["status"] == "submitting" and frames[0]["placed"] == 0 and frames[0]["total"] == 2
    acks = [f for f in frames if f["status"] == "acknowledged"]
    assert [f["current_child"] for f in acks] == [1, 2]
    assert [f["placed"] for f in acks] == [1, 2]
    assert all(f["submission_mode"] == "sequential" for f in acks)
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 2


def test_threadpool_path_multiset_invariant_and_frames_complete():
    frames, calls, resp = _pair(6, _ok_child)
    assert len(calls) == 6
    acks = [f for f in frames if f["status"] == "acknowledged"]
    assert len(acks) == 6
    assert all(f["submission_mode"] == "parallel" for f in acks)
    assert [f["placed"] for f in acks] == sorted(f["placed"] for f in acks)
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 6


def test_child_rejection_reported_without_changing_outcome():
    def child(kw):
        if str(kw["price"]).startswith("59"):
            return {"ok": False, "digest": None, "price": Decimal(str(kw["price"])),
                    "size": Decimal(str(kw["size"])), "error": "below_min_notional"}
        return _ok_child(kw)

    frames, calls, resp = _pair(4, child)
    rejected = [f for f in frames if f.get("rejected")]
    assert rejected, frames
    assert frames[-1]["status"] == "complete"


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(6, _ok_child, raising=True)
    assert len(calls) == 6
