"""Execution-isolation tests for Reya ladder progress.

The REAL ``_ladder`` runs (validation, resting-order room check, price/size
planning, the sequential per-child loop with its accepted/rejected/ambiguous
handling, and result construction). The venue seam is
``_submit_limit_resilient`` (one call per child). Each scenario runs with and
without ``on_progress`` and asserts identical per-child submissions and an
identical final result.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import pytest

from plugins.trade.agents import x_reya_agent as reya


MARKET = {"symbol": "BTCUSD", "marketId": 1, "tickSize": "0.1", "qtyStepSize": "0.001"}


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
    monkeypatch.setattr(reya, "_need_creds", lambda account, op: ({"account": account, "key": "k"}, None))
    monkeypatch.setattr(reya, "_resolve_market", lambda symbol: dict(MARKET))
    monkeypatch.setattr(reya, "_resting_counts", lambda creds, native: (0, 0))
    monkeypatch.setattr(reya, "_perp_account_id", lambda creds: 1)
    monkeypatch.setattr(reya, "_order_resting", lambda creds, **kw: False)
    monkeypatch.setattr(reya.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, submit, progress=None):
    calls: List[str] = []

    def recording(creds, *, symbol, market_id, account_id, is_buy, qty, limit_px):
        calls.append(f"{limit_px}|{qty}|{is_buy}")
        return submit(len(calls))

    with mock.patch.object(reya, "_submit_limit_resilient", side_effect=recording):
        resp = reya._ladder("amiroo", _request(count, progress))
    return calls, resp


def _ok(n) -> Tuple[str, Optional[str]]:
    return ("accepted", f"r{n}")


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
    assert on_c == off_c, "per-child submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_sequential_success_invariant():
    frames, calls, resp = _pair(4, _ok)
    assert len(calls) == 4
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 4
    assert frames[-1]["status"] == "complete"
    assert all(f["submission_mode"] == "sequential" for f in frames)


def test_ambiguous_child_stops_and_is_reported():
    def submit(n):
        return ("ambiguous", None) if n == 2 else _ok(n)

    frames, calls, resp = _pair(4, submit)
    assert len(calls) == 2, "an ambiguous submission stops the ladder"
    # The envelope stays success=True (no retry), but the ambiguity must be
    # explicit and the ladder must not claim verification.
    assert resp.data["uncertain"] == 1
    assert resp.ladder is not None and resp.ladder.verified is False


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(4, _ok, raising=True)
    assert len(calls) == 4
