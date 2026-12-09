"""Execution-isolation tests for Apex ladder progress.

The REAL ``_execute_ladder`` runs (validation, market resolution, child
planning/filtering, chunking, the per-batch loop and result construction). The
venue seam is the SDK client returned by ``_client_for_credentials``; its
``create_batch_orders_v3`` is replaced with a recorder. Each scenario runs with
and without ``on_progress`` and asserts identical chunk submissions and an
identical final result.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_apex_agent as apex


META = {
    "symbol": "BTC-USDT",
    "tickSize": "1",
    "stepSize": "0.001",
    "minOrderSize": "0.001",
}


def _request(count: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "account": "amiroo",
        "symbol": "BTC-USDT",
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
    def __init__(self, calls: List[int]):
        self._calls = calls
        self.accountV3 = {
            "id": "1",
            "spotAccount": {"defaultSubAccountId": "0"},
            "contractAccount": {"takerFeeRate": "0.0005", "makerFeeRate": "0.0002"},
        }

    def set_default_account_type(self, *_a, **_k):
        return None

    def configs_v3(self, *_a, **_k):
        return None

    def get_account_v3(self, *_a, **_k):
        return None

    def create_batch_orders_v3(self, models):
        self._calls.append(len(models))
        return [{"id": 7000 + i} for i in range(len(models))]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(apex, "_resolve_credentials", lambda account: ({"account": account, "key": "k"}, None))
    monkeypatch.setattr(apex, "_apex_fetch_supported_markets", lambda client: [dict(META)])
    monkeypatch.setattr(apex, "_apex_resolve_symbol", lambda requested, contracts: dict(META))
    monkeypatch.setattr(apex, "_apex_prepare_trading_context", lambda client, *, symbol: "primary")
    monkeypatch.setattr(apex.time, "sleep", lambda *_a, **_k: None)


def _run(count: int, progress=None):
    calls: List[int] = []
    client = _FakeClient(calls)
    with mock.patch.object(apex, "_client_for_credentials", return_value=client):
        resp = apex._execute_ladder(_request(count, progress))
    return calls, resp


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": {k: v for k, v in data.items() if "time" not in k and "elapsed" not in k},
        "ladder": repr(resp.ladder),
    }


def _pair(count: int, *, raising: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_c, off = _run(count)
    on_c, on = _run(count, progress=explode if raising else capture)
    assert on_c == off_c, "chunk submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    return frames, off_c, on


def test_chunked_success_invariant():
    frames, calls, resp = _pair(25)
    assert calls == [10, 10, 5], calls
    assert frames[0]["status"] == "submitting" and frames[0]["total"] == 25
    assert frames[-1]["status"] == "complete"
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _pair(25, raising=True)
    assert calls == [10, 10, 5]
