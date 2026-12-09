"""Regression tests for the OndoPerps ladder batch-error handler fix.

PRE-EXISTING DEFECT (origin/main): the chunked-batch handler read ``exc.code``
on ``OndoHTTPError``, which only defines ``status``/``path``/``body``. Any HTTP
failure on a ladder chunk raised AttributeError and masked the real batch
failure (and the ``HTTP {exc.code}`` fallback in the cancel path had the same
problem when the body was empty).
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


def _request(count: int) -> Dict[str, Any]:
    return {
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


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(ondo, "_lookup_credentials", lambda account: {"account": account, "key": "k"})
    monkeypatch.setattr(ondo, "_resolve_market_metadata", lambda credentials, symbol: (dict(METADATA), None))
    monkeypatch.setattr(ondo.time, "sleep", lambda *_a, **_k: None)


def _run(count, post):
    calls: List[int] = []

    def recording(credentials, path, body, *a, **k):
        calls.append(len(body.get("orders", [])))
        return post(len(calls), body)

    with mock.patch.object(ondo, "_signed_post", side_effect=recording), \
            mock.patch.object(ondo, "_verify_snapshot_with_backoff", return_value=True):
        resp = ondo._ladder("amiroo", _request(count))
    return calls, resp


def _added(body):
    return {"addedOrders": [{"orderId": str(1000 + i)} for i, _ in enumerate(body["orders"])],
            "failedOrders": []}


def test_http_error_chunk_reports_status_without_attributeerror():
    def post(n, body):
        if n == 2:
            raise ondo.OndoHTTPError(status=429, path="/v1/perps/orders/batch", body="too_many_requests")
        return _added(body)

    calls, resp = _run(45, post)
    # 2 chunks attempted, then the ladder stops (no retry).
    assert calls == [20, 20]
    assert resp is not None
    batches = resp.ladder.batches if resp.ladder is not None else []
    # The failed chunk must record the real HTTP status, not crash.
    reasons = [b.get("reason") for b in batches if not b.get("ok")]
    assert reasons and any("429" in str(r) for r in reasons), reasons
    assert "AttributeError" not in json.dumps(resp.data, default=str)


def test_http_error_with_empty_body_does_not_raise():
    def post(n, body):
        if n == 1:
            raise ondo.OndoHTTPError(status=500, path="/v1/perps/orders/batch", body="")
        return _added(body)

    calls, resp = _run(45, post)
    assert calls == [20]
    assert resp is not None
    assert "AttributeError" not in json.dumps(resp.data, default=str)


def test_success_path_unchanged():
    calls, resp = _run(45, lambda n, body: _added(body))
    assert calls == [20, 20, 5]
    assert resp.success is True
