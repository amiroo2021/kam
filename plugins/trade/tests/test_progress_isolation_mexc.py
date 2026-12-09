"""Execution-isolation tests for MEXC Spot ladder progress.

Each scenario runs the REAL ``spot.execute`` ladder path twice: once with an
``on_progress`` callback and once without. ``_signed_request`` is the only
HTTP seam and is recorded. The tests assert that enabling progress changes
none of: the ordered list of submission calls, their payloads, the batch
sizes, the retry/unknown behaviour, or the final result. They also capture
the progress frames so the transition sequence can be inspected.

No network I/O: every write path is mocked.
"""
from __future__ import annotations

import io
import json
import urllib.error
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

from plugins.trade.agents import x_mexc_agent_spot as spot


SYMBOL = "SOLUSDC"


def _children(n: int) -> List[Dict[str, Any]]:
    out = []
    for i in range(n):
        qty = f"{(i + 1) * Decimal('0.000001'):f}".rstrip("0").rstrip(".") or "0"
        price = (Decimal("100") - Decimal("0.01") * i).quantize(Decimal("0.01"))
        out.append({
            "symbol": SYMBOL,
            "side": "BUY",
            "quantity": qty,
            "price": str(price),
            "client_order_id": f"lad_abc123_{i:03d}",
            "instrument": {"symbol": SYMBOL},
        })
    return out


def _request(n: int, progress: Optional[Any] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "operation": "ladder",
        "exchange": "mexc",
        "account": "amiroo",
        "children": _children(n),
    }
    if progress is not None:
        body["on_progress"] = progress
    return body


def _accept_all(_c, method, path, params=None):
    if method.upper() == "POST" and path == "/api/v3/batchOrders":
        batch = json.loads((params or {}).get("batchOrders", "[]"))
        return [
            {"orderId": f"x{i}", "clientOrderId": b.get("newClientOrderId"),
             "symbol": SYMBOL, "price": b["price"], "origQty": b["quantity"], "status": "NEW"}
            for i, b in enumerate(batch)
        ]
    return []


def _http_error(code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.mexc.com", code, "err", {}, io.BytesIO(body.encode()))


class _Recorder:
    """Wraps a responder and records every submission-relevant call."""

    def __init__(self, responder):
        self.responder = responder
        self.calls: List[tuple] = []

    def __call__(self, creds, method, path, params=None):
        self.calls.append((method.upper(), path, json.dumps(dict(params or {}), sort_keys=True)))
        return self.responder(creds, method, path, params)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    monkeypatch.setenv("MEXC_AMIROO_ACCESSKEY", "key")
    monkeypatch.setenv("MEXC_AMIROO_SECRETKEY", "secret")
    spot._MARKET_CACHE.update({"ts": 0.0, "symbols": [], "by_symbol": {}})
    balance = mock.Mock(
        success=True,
        error=None,
        data={"assets": [
            {"asset": "USDC", "free": "1000000", "locked": "0"},
            {"asset": "SOL", "free": "1000000", "locked": "0"},
        ]},
    )
    with mock.patch.object(spot, "_balance", return_value=balance), \
            mock.patch.object(spot, "_load_dotenv_values", return_value={}), \
            mock.patch.object(spot, "_ladder_new_execution_id", return_value="exec0001"), \
            mock.patch.object(spot.time, "sleep", lambda *_a, **_k: None):
        yield
    spot._MARKET_CACHE.update({"ts": 0.0, "symbols": [], "by_symbol": {}})


def _run(n: int, responder, progress=None):
    rec = _Recorder(responder)
    with mock.patch.object(spot, "_signed_request", side_effect=rec):
        resp = spot.execute(_request(n, progress))
    return rec.calls, resp


def _result_fingerprint(resp) -> Dict[str, Any]:
    """Final result fields. Timing-only keys are excluded."""
    data = dict(resp.data or {}) if isinstance(resp.data, dict) else {}
    data = {k: v for k, v in data.items() if "elapsed" not in k and "time" not in k and "ms" not in k}
    return {
        "success": resp.success,
        "error": (resp.error.code if resp.error else None),
        "data": json.loads(json.dumps(data, default=str, sort_keys=True)),
    }


def _assert_isolated(n: int, responder_factory, *, on_progress_raises: bool = False):
    frames: List[Dict[str, Any]] = []

    def capture(payload):
        frames.append(dict(payload))

    def exploding(payload):
        raise RuntimeError("telegram edit failed")

    off_calls, off_resp = _run(n, responder_factory())
    on_calls, on_resp = _run(n, responder_factory(), progress=exploding if on_progress_raises else capture)

    assert on_calls == off_calls, "submission call sequence/payloads changed when progress enabled"
    assert _result_fingerprint(on_resp) == _result_fingerprint(off_resp), "final result changed"
    print('FRAMES_JSON', json.dumps(frames, default=str))
    return frames, off_calls, on_resp


# ── scenarios ──────────────────────────────────────────────────────────────

def test_single_batch_success_progress_is_invariant_and_frames_are_monotone():
    frames, calls, resp = _assert_isolated(10, lambda: _accept_all)
    assert resp.success
    batch_calls = [c for c in calls if c[1] == "/api/v3/batchOrders"]
    assert len(batch_calls) == 1
    assert frames[0]["status"] == "submitting" and frames[0]["placed"] == 0 and frames[0]["total"] == 10
    assert frames[-1]["status"] == "complete" and frames[-1]["placed"] == 10
    vols = [Decimal(f["accepted_volume"]) for f in frames if f.get("accepted_volume") not in (None, "")]
    assert vols == sorted(vols), "accepted volume must be cumulative"
    assert all(f["submission_mode"] == "batch" for f in frames)


def test_multi_batch_success_batch_sizes_unchanged_and_per_batch_frames():
    frames, calls, resp = _assert_isolated(45, lambda: _accept_all)
    assert resp.success
    sizes = [len(json.loads(json.loads(c[2])["batchOrders"])) for c in calls if c[1] == "/api/v3/batchOrders"]
    assert sizes == [20, 20, 5], sizes
    ack = [f for f in frames if f["status"] == "acknowledged"]
    assert [f["current_batch"] for f in ack] == [1, 2, 3]
    assert [f["placed"] for f in ack] == [20, 40, 45]
    assert frames[0]["total"] == 45 and frames[-1]["placed"] == 45


def test_partial_rejection_stops_ladder_and_frames_report_rejected_batch():
    def responder_factory():
        state = {"n": 0}

        def responder(_c, method, path, params=None):
            if method.upper() == "POST" and path == "/api/v3/batchOrders":
                state["n"] += 1
                if state["n"] == 2:
                    raise _http_error(400, '{"code":700001,"msg":"rejected"}')
            return _accept_all(_c, method, path, params)

        return responder

    frames, calls, resp = _assert_isolated(45, responder_factory)
    batch_calls = [c for c in calls if c[1] == "/api/v3/batchOrders"]
    assert len(batch_calls) == 2, "ladder must stop after the rejected batch (no retry)"
    # The 400 is classified by the existing agent as an UNKNOWN outcome (stop, no retry).
    assert resp.data["unknown"] > 0 or resp.data["rejected"] > 0, resp.data
    bad = [f for f in frames if f["status"] in {"rejected", "unknown"}]
    assert bad, frames
    assert frames[-1]["status"] == "complete"


def test_throttled_429_is_unknown_stop_not_retried():
    def responder_factory():
        def responder(_c, method, path, params=None):
            if method.upper() == "POST" and path == "/api/v3/batchOrders":
                raise _http_error(429, '{"code":429,"msg":"too many requests"}')
            return _accept_all(_c, method, path, params)
        return responder

    frames, calls, resp = _assert_isolated(10, responder_factory)
    assert len([c for c in calls if c[1] == "/api/v3/batchOrders"]) == 1, "429 must not be retried"
    assert any(f["status"] == "unknown" for f in frames)


def test_raising_progress_callback_cannot_interrupt_execution():
    frames, calls, resp = _assert_isolated(45, lambda: _accept_all, on_progress_raises=True)
    assert resp.success
    assert len([c for c in calls if c[1] == "/api/v3/batchOrders"]) == 3
