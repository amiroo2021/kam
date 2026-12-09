"""Execution-isolation tests for EdgeX ladder progress.

The REAL ``_ladder`` runs (validation, open-order cap preflight, price/size
planning, pacing, retry and result construction). The venue seam is the SDK
client returned by ``_build_client``; its ``create_limit_order`` coroutine is
replaced with a recorder. Each scenario runs with and without ``on_progress``
and asserts identical per-child submissions (count, order, size/price) and an
identical final result.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_edgex_agent as edgex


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


class _FakeClient:
    def __init__(self, calls: List[str], fail_at: Optional[int] = None):
        self._calls = calls
        self._fail_at = fail_at

    async def create_limit_order(self, *, contract_id, size, price, side):
        self._calls.append(f"{price}|{size}|{side}")
        if self._fail_at is not None and len(self._calls) == self._fail_at:
            raise RuntimeError("venue rejected")
        return {"orderId": f"ex{len(self._calls)}"}

    async def close(self):
        return None


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(edgex, "_credentials", lambda account: {"account": account, "signer_key": "k"})
    monkeypatch.setattr(edgex, "_resolve_contract", lambda symbol: ("BTCUSD", "BTCUSD"))
    monkeypatch.setattr(edgex, "_contract_rules", lambda cid: (Decimal("0.01"), Decimal("0.001"), Decimal("0.001")))
    monkeypatch.setattr(edgex, "_active_orders", lambda creds: [])
    monkeypatch.setattr(edgex, "_verify_ladder_submission",
                        lambda creds, cid, side, kids: (True, [c["order_id"] for c in kids]))
    monkeypatch.setattr(edgex.asyncio, "sleep", _async_noop)


async def _async_noop(*_a, **_k):
    return None


def _run(count: int, progress=None, fail_at=None):
    calls: List[str] = []
    monkeypatch_client = _FakeClient(calls, fail_at=fail_at)
    with mock.patch.object(edgex, "_build_client", return_value=monkeypatch_client):
        resp = edgex._ladder(_request(count, progress))
    return calls, resp


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
        "ladder": repr(resp.ladder),
    }


def _pair(count: int, *, fail_at=None, raising=False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count, fail_at=fail_at)
    on_c, on = _run(count, progress=explode if raising else capture, fail_at=fail_at)
    assert on_c == off_c, "per-child submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_sequential_success_invariant():
    frames, calls, resp = _pair(7)
    assert len(calls) == 7
    assert resp.success, resp.error
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 7
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 7
    assert all(f["submission_mode"] == "sequential" for f in frames)


def test_child_failure_stops_identically():
    frames, calls, resp = _pair(7, fail_at=4)
    assert len(calls) == 4
    assert not resp.success or resp.ladder.partial


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(7, raising=True)
    assert len(calls) == 7
