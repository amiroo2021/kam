"""Execution-isolation tests for Lighter ladder progress.

The REAL ``_execute_ladder`` runs (validation, market resolution, child
planning, chunking, the per-batch loop with its pacing/limiter bookkeeping and
result construction). The venue seam is the async
``_submit_ladder_batch_on_holder_loop`` (one call per chunk), invoked through a
fake signer holder. Each scenario runs with and without ``on_progress`` and
asserts identical batch submissions and an identical final result.
"""
from __future__ import annotations

import asyncio
import json
import re
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_lighter_agent as lt


MARKET = {
    "symbol": "BTC-USD",
    "size_decimals": 3,
    "price_decimals": 1,
    "min_base_amount": Decimal("0.001"),
    "supported_size_decimals": 3,
    "supported_price_decimals": 1,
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


class _FakeHolder:
    def __init__(self, *a, **k):
        pass

    def run(self, fn):
        return asyncio.run(fn())

    def close(self):
        return None


class _FakeLimiter:
    def acquire(self):
        return None


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(lt, "_lookup_credentials",
                        lambda account: {"account": account, "base_url": "https://x", "key": "k",
                                         "api_key_index": 0, "account_index": 1})
    monkeypatch.setattr(lt, "_resolve_market", lambda base_url, symbol: dict(MARKET))
    monkeypatch.setattr(lt, "_build_lighter_ladder_children",
                        lambda **kw: ([{"price": Decimal("60000") - i, "size": Decimal("0.1")}
                                       for i in range(int(kw["order_count"]))], Decimal("1"), 0))
    monkeypatch.setattr(lt, "_LighterSignerHolder", _FakeHolder)
    monkeypatch.setattr(lt, "_get_lighter_limiter", lambda credentials: _FakeLimiter())
    monkeypatch.setattr(lt, "_get_lighter_tier_budget", lambda *a, **k: 10 ** 9)
    monkeypatch.setattr(lt, "_get_lighter_tier_policy", lambda credentials: {})
    monkeypatch.setattr(lt, "_lighter_ladder_chunk_size", lambda transport, budget: 5)
    monkeypatch.setattr(lt, "_LighterWsSession", mock.MagicMock(open=mock.MagicMock(side_effect=RuntimeError("no ws"))))
    monkeypatch.setattr(lt, "_ladder_log", lambda *a, **k: None)
    monkeypatch.setattr(lt.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, submit, progress=None):
    calls: List[str] = []

    async def recording(**kw):
        kids = kw.get("children") or []
        calls.append(json.dumps([{"price": str(c["price"]), "size": str(c["size"])} for c in kids], sort_keys=True))
        return submit(len(calls), kids)

    with mock.patch.object(lt, "_submit_ladder_batch_on_holder_loop", side_effect=recording):
        resp = lt._execute_ladder(_request(count, progress))
    return calls, resp


def _ok(n, kids):
    # The ladder only continues to the next batch when every child is
    # API_ACCEPTED (see the outcome dispatch in x_lighter_agent.py).
    return {
        "outcome": "success",
        "per_tx": [{"index": i, "status": "API_ACCEPTED", "tx_hash": f"0x{n}{i}"}
                   for i in range(len(kids))],
        "accepted_count": len(kids),
        "rejected_count": 0,
        "unknown_count": 0,
        "nonces": [n * 100 + i for i in range(len(kids))],
    }


def _fingerprint(resp) -> Dict[str, Any]:
    ladder = resp.ladder
    # Compare execution outcome, not per-run ids. A prior suite test can leave
    # a nonce or correlation counter that makes two otherwise identical runs
    # differ in order-id text. Submission payloads are compared separately.
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "requested": getattr(ladder, "requested_order_count", None),
        "submitted": getattr(ladder, "submitted_order_count", None),
        "accepted": getattr(ladder, "accepted_child_count", None),
        "rejected": getattr(ladder, "rejected_child_count", None),
        "uncertain": getattr(ladder, "uncertain_child_count", None),
        "not_attempted": getattr(ladder, "not_attempted_child_count", None),
        "verified": getattr(ladder, "verified", None),
        "partial": getattr(ladder, "partial", None),
        "status": getattr(ladder, "status", None),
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
    frames, calls, resp = _pair(12, _ok)
    assert len(calls) == 3, "chunk size 5 over 12 children"
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 12
    assert frames[-1]["status"] == "complete"
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_unknown_batch_is_reported_identically():
    def submit(n, kids):
        if n == 2:
            return {"outcome": "unknown", "per_tx": [], "accepted_count": 0,
                    "rejected_count": 0, "unknown_count": len(kids), "nonces": []}
        return _ok(n, kids)

    frames, calls, resp = _pair(12, submit)
    assert len(calls) >= 2


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(12, _ok, raising=True)
    assert len(calls) == 3
