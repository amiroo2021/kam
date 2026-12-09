"""Regression tests for the Vestmarkets ladder result-construction fix.

PRE-EXISTING DEFECT (origin/main and the production baseline 8d3acbf):
``_ladder`` passed ``child_diagnostics=`` to ``CanonicalLadderResult``, which
no longer defines that field (removed in ed0f68a). The constructor raised
TypeError AFTER the child orders had already been submitted, so a successful
submission could be reported as a failure.

The fix removes the unsupported kwarg and surfaces the diagnostics through the
supported ``data`` field instead. These tests cover successful, partial,
rejected and ambiguous outcomes and assert that result construction never
converts a submitted ladder into a failure.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_vestmarkets_agent as vest


ROW = {
    "symbol": "BTC-PERP",
    "name": "BTC-PERP",
    "priceIncrement": "1",
    "sizeIncrement": "0.001",
    "minSize": "0.001",
    "minNotional": "5",
    "status": "TRADING",
    "price_decimals": 0,
    "size_decimals": 3,
}

CREDS = {
    "account": "amiroo",
    "public_key": "pk",
    "signing_key": "0x" + "3" * 64,
    "sign_private_key": "0x" + "3" * 64,
    "primary_address": "0x" + "4" * 40,
    "api_key": "k",
    "api_secret": "s",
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
    monkeypatch.setattr(vest, "_lookup_credentials", lambda account: dict(CREDS))
    monkeypatch.setattr(vest, "_normalize_signing_key", lambda value: value)
    monkeypatch.setattr(vest, "_fetch_catalog", lambda credentials: [dict(ROW)])
    monkeypatch.setattr(vest, "_vest_resolve_symbol", lambda requested, catalog: [dict(ROW)])
    monkeypatch.setattr(vest, "_vest_price_increment_from_row", lambda row: Decimal("1"))
    monkeypatch.setattr(vest, "_fetch_next_nonce", lambda credentials: 1000)
    monkeypatch.setattr(vest, "_now_ms", lambda: 1_700_000_000_000)
    monkeypatch.setattr(vest.time, "sleep", lambda *_a, **_k: None)


def _run(count, submit, verify=True):
    nonce = {"n": 1000}

    def allocate(credentials, *, now_ms=None):
        nonce["n"] += 1
        return nonce["n"]

    def build(**kw):
        return {
            "order": {"time": 1_700_000_000_000, "nonce": int(kw.get("nonce", 0) or 0),
                      "limitPrice": str(kw.get("limit_price", kw.get("price", "")))},
            "signature": "sig",
        }

    def recording_submit(credentials, payload):
        return submit(len(submitted), payload)

    submitted: List[str] = []

    def submit_wrapper(credentials, payload):
        submitted.append(json.dumps(payload, sort_keys=True, default=str))
        return submit(len(submitted), payload)

    def verify_fn(credentials, order_id, **kw):
        if isinstance(verify, bool):
            return verify, {}
        return verify(order_id)

    with mock.patch.object(vest, "_allocate_nonce", side_effect=allocate), \
            mock.patch.object(vest, "_build_new_order_payload", side_effect=build), \
            mock.patch.object(vest, "_submit_new_order", side_effect=submit_wrapper), \
            mock.patch.object(vest, "_verify_order_status", side_effect=verify_fn):
        resp = vest._ladder("amiroo", _request(count))
    return submitted, resp


def _ok(n, payload):
    return {"id": f"0x{n:064x}", "status": "NEW"}


def test_success_does_not_raise_typeerror_and_exposes_diagnostics():
    submitted, resp = _run(3, _ok)
    assert len(submitted) == 3
    assert resp.success is True, resp.error
    assert isinstance(resp.data, dict)
    diags = resp.data.get("child_diagnostics")
    assert isinstance(diags, list) and len(diags) == 3
    assert resp.data.get("failed_children") == []


def test_partial_failure_is_reported_without_losing_submissions():
    def submit(n, payload):
        if n == 2:
            raise vest.VestHTTPError(status=400, path="/orders",
                                     body='{"code":1023,"message":"stale nonce"}')
        return _ok(n, payload)

    submitted, resp = _run(3, submit)
    assert len(submitted) == 3
    # The successful children must not be reported as failed.
    assert resp.success is True, resp.error
    assert resp.data.get("failed_children")
    assert len(resp.data.get("child_diagnostics") or []) == 3


def test_all_rejected_does_not_raise_typeerror_and_marks_partial():
    """All children rejected: result construction must not raise.

    PRE-EXISTING BEHAVIOUR (unchanged by this fix): the ladder returns a
    success envelope carrying ``status="partial"`` / ``verified=False`` with
    the rejections in ``data["failed_children"]`` and a group
    ``exchange_reason``. There is no all-failed ``make_failure`` path. This
    test pins that behaviour so the TypeError cannot reappear.
    """
    def submit(n, payload):
        raise vest.VestHTTPError(status=400, path="/orders",
                                 body='{"code":1023,"message":"rejected"}')

    submitted, resp = _run(2, submit)
    assert len(submitted) == 2
    ladder = resp.ladder
    assert ladder is not None
    assert ladder.verified is False
    assert ladder.partial is True
    assert ladder.status == "partial"
    assert len(resp.data["failed_children"]) == 2
    assert "child_diagnostics" not in str(resp.error)
    # The failure must be explained, not silent.
    assert ladder.exchange_reason and "rejected" in ladder.exchange_reason


def test_ambiguous_verification_keeps_unverified_child_flags():
    """An inconclusive per-child verification must be recorded as unverified.

    ``CanonicalLadderResult.verified`` means "every child was submitted", so it
    is True here. The genuine verification outcome lives in each batch row's
    ``verified_ok`` flag, which must be False. Nothing may claim confirmation.
    """
    def verify(order_id):
        return False, {"reason": "inconclusive"}

    submitted, resp = _run(2, _ok, verify=verify)
    assert len(submitted) == 2
    ladder = resp.ladder
    assert ladder is not None
    assert len(ladder.batches) == 2
    assert all(row["verified_ok"] is False for row in ladder.batches)
    # Diagnostics still surface through the supported data field.
    assert len(resp.data["child_diagnostics"]) == 2
