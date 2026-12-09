"""Execution-isolation tests for Hyperliquid Spot ladder progress.

The REAL ``_ladder`` runs (planning, validation, durable record, result
construction). The venue seam is ``_submit_batch`` (one call = one
``bulk_orders`` batch). Each scenario runs twice, with and without
``on_progress``, and asserts identical batch submissions, batch sizes, retry
behaviour, and final result. No network I/O.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_hyperliquid_spot_ladder as ladder

WALLET = "0x" + "a" * 40
ACCOUNT = "BASED"

SPOT_META = {
    "tokens": [
        {"name": "USDC", "index": 0, "szDecimals": 8, "weiDecimals": 8, "isCanonical": True},
        {"name": "HYPE", "fullName": "Hyperliquid", "index": 150, "szDecimals": 2, "weiDecimals": 8},
    ],
    "universe": [{"name": "@107", "tokens": [150, 0], "index": 107, "isCanonical": False}],
}
HYPE_MARKET = {
    "name": "HYPE/USDC", "base": "HYPE", "quote": "USDC",
    "display_base": "HYPE", "display_quote": "USDC",
    "universe_index": 107, "asset_id": 10107, "coin": "@107",
    "size_increment": Decimal("0.01"), "price_increment": Decimal("0.000001"),
    "minimum_size": Decimal("0.01"), "minimum_notional": Decimal("10"),
    "size_step": Decimal("0.01"), "price_tick": Decimal("0.000001"),
    "min_notional": Decimal("10"), "min_qty": Decimal("0.01"), "max_qty": Decimal("0"),
}


def _children(count: int) -> List[Dict[str, Any]]:
    out = []
    for index in range(count):
        price = (Decimal("40") - Decimal("0.1") * index).quantize(Decimal("0.000001"))
        out.append({
            "symbol": "HYPEUSDC", "side": "BUY", "quantity": "2.56",
            "price": format(price.normalize(), "f"),
            "client_order_id": f"0x{index:032x}",
            "instrument": HYPE_MARKET,
        })
    return out


def _request(n: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {"operation": "ladder", "account": ACCOUNT, "children": _children(n)}
    if progress is not None:
        body["on_progress"] = progress
    return body


def _accepted_outcome(batch):
    return {
        "kind": "OK", "message": None, "error_code": None,
        "statuses": [{"resting": {"oid": 5000 + i}} for i, _ in enumerate(batch)],
    }


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    monkeypatch.setattr(ladder, "_lookup_credentials", lambda account: (WALLET, "secret"))
    monkeypatch.setattr(ladder, "_build_exchange_client", lambda account: (object(), WALLET, "secret"))
    monkeypatch.setattr(ladder, "_fetch_spot_balances", lambda wallet: [
        {"coin": "USDC", "total": "1000000", "hold": "0"},
        {"coin": "HYPE", "total": "1000000", "hold": "0"},
    ])
    monkeypatch.setattr(ladder, "_fetch_spot_meta", lambda: SPOT_META)
    monkeypatch.setattr(ladder, "_market", lambda account, symbol: dict(HYPE_MARKET))
    monkeypatch.setattr(ladder, "_post_info", lambda payload, timeout=10: [])
    monkeypatch.setattr(ladder, "_ladder_new_execution_id", lambda *a, **k: "0123456789abcdef", raising=False)


def _run(n: int, submit, progress=None):
    # Each run gets a fresh durable-record home so a prior run's persisted
    # ladder record cannot change what the second run submits.
    import os
    import tempfile
    os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="hl_iso_")
    calls: List[Dict[str, Any]] = []

    def recording_submit(client, batch, market):
        calls.append({"size": len(batch), "ids": [str(c.get("client_order_id")) for c in batch],
                      "prices": [str(c.get("price")) for c in batch]})
        return submit(batch)

    with mock.patch.object(ladder, "_submit_batch", side_effect=recording_submit):
        resp = ladder._ladder(ACCOUNT, _request(n, progress))
    return calls, resp


def _fingerprint(resp) -> Dict[str, Any]:
    data = resp.data if isinstance(resp.data, dict) else {}
    data = {k: v for k, v in data.items() if not any(t in k for t in ("elapsed", "time", "ms", "updated"))}
    return {
        "success": bool(resp.success),
        "error": (resp.error.code if getattr(resp, "error", None) else None),
        "data": json.loads(json.dumps(data, default=str, sort_keys=True)),
    }


def _isolated_pair(n: int, submit_factory, *, raising_progress: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def explode(payload):
        raise RuntimeError("telegram edit failed")

    off_calls, off = _run(n, submit_factory())
    on_calls, on = _run(n, submit_factory(), progress=explode if raising_progress else capture)
    assert on_calls == off_calls, "batch submissions changed when progress enabled"
    assert _fingerprint(on) == _fingerprint(off), "final result changed when progress enabled"
    print('FRAMES_JSON', json.dumps(frames, default=str))
    return frames, off_calls, on


def test_multi_batch_success_invariant_and_monotone_frames():
    frames, calls, resp = _isolated_pair(90, lambda: _accepted_outcome)
    assert resp.success
    assert len(calls) >= 2, "expected a multi-batch ladder"
    assert sum(c["size"] for c in calls) == 90
    assert frames[0]["status"] == "submitting" and frames[0]["placed"] == 0 and frames[0]["total"] == 90
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 90
    ack = [f for f in frames if f["status"] == "acknowledged"]
    assert [f["current_batch"] for f in ack] == list(range(1, len(calls) + 1))
    assert [f["placed"] for f in ack] == sorted(f["placed"] for f in ack)
    vols = [Decimal(f["accepted_volume"]) for f in ack]
    assert vols == sorted(vols), "accepted volume must be cumulative"
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_ambiguous_batch_error_stops_without_retry_and_reports_unknown():
    def submit_factory():
        state = {"n": 0}  # fresh per run: each run must see its own batch sequence

        def submit(batch):
            state["n"] += 1
            if state["n"] == 2:
                return {"kind": "AMBIGUOUS_ERROR", "message": "timed out", "error_code": "TIMEOUT"}
            return _accepted_outcome(batch)
        return submit

    frames, calls, resp = _isolated_pair(90, submit_factory)
    assert len(calls) == 2, "ambiguous outcome must stop the ladder without a retry"
    unknown = [f for f in frames if f["status"] == "unknown"]
    assert unknown and unknown[0]["unknown"] > 0
    assert frames[-1]["status"] == "complete"


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _isolated_pair(90, lambda: _accepted_outcome, raising_progress=True)
    assert resp.success
    assert sum(c["size"] for c in calls) == 90
