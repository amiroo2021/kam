"""Execution-isolation tests for QFEX ladder progress.

The REAL ``_ladder`` runs (validation, refdata resolution, price/size planning,
the sequential per-child loop, bookkeeping and result construction). The venue
seam is ``_new_order`` (one call per child). ``client_order_id`` is generated
randomly per child, so it is normalised for the payload comparison while still
being required to be unique. Each scenario runs with and without
``on_progress`` and asserts identical per-child submissions and result.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_qfex_agent as qfex


ROW = {"tick_size": "0.1", "lot_size": "0.001", "min_quantity": "0.001"}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTCUSD",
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
    monkeypatch.setattr(qfex, "_lookup_credentials", lambda account: {"account": account, "key": "k"})
    monkeypatch.setattr(qfex, "_native_symbol", lambda symbol: "BTCUSD")
    monkeypatch.setattr(qfex, "_qfex_side", lambda side: side.upper())
    monkeypatch.setattr(qfex, "_find_refdata_symbol", lambda native: dict(ROW))
    monkeypatch.setattr(qfex, "_display_symbol", lambda native: native)
    monkeypatch.setattr(qfex.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, order, progress=None):
    calls: List[str] = []
    seen: set = set()

    def recording(account, body):
        cid = body.get("client_order_id")
        assert cid and cid not in seen, "client_order_id must be unique per child"
        seen.add(cid)
        norm = dict(body)
        norm["client_order_id"] = f"<cid#{len(calls) + 1}>"
        calls.append(json.dumps(norm, sort_keys=True, default=str))
        return order(len(calls))

    with mock.patch.object(qfex, "_new_order", side_effect=recording):
        resp = qfex._ladder("amiroo", _request(count, progress))
    return calls, resp


def _ok(n):
    return SimpleNamespace(
        success=True, error=None,
        order=SimpleNamespace(verified=True, exchange_order_id=f"q{n}"),
    )


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
        # client_order_id is a random 32-hex token generated per child.
        "ladder": re.sub(r"[0-9a-f]{32}", "<cid>", repr(resp.ladder)),
    }


def _pair(count: int, order, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count, order)
    on_c, on = _run(count, order, progress=explode if raising else capture)
    assert on_c == off_c, "per-child submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_sequential_success_invariant():
    frames, calls, resp = _pair(4, _ok)
    assert len(calls) == 4
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 4
    assert frames[-1]["status"] == "complete"
    assert all(f["submission_mode"] == "sequential" for f in frames)


def test_child_failure_is_reported_identically():
    def order(n):
        if n == 3:
            return SimpleNamespace(success=False, error=SimpleNamespace(code="QFEX_REJECTED"),
                                   order=None)
        return _ok(n)

    frames, calls, resp = _pair(4, order)
    # QFEX stops the ladder on the first child failure (existing behaviour).
    assert len(calls) == 3


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(4, _ok, raising=True)
    assert len(calls) == 4
