"""Phase 1 regression tests - the Bulk duplicate-close guard.

ROOT CAUSE (2026-11-29, production `bulk/amiroo` BTC-USD long):

``CLOSE_IN_PROGRESS`` was raised because the guard counted a RESTING STOP
LOSS as a pending close. On Bulk's trigger book the size sign reflects the
TRIGGER LEG (above = positive, below = negative), not the close side, so the
stop-loss resting BELOW a long position looked exactly like a "sell" order -
and "sell" is the close side for that long.

The live production rows that triggered it (read-only, 2026-11-29):

    position : BTC-USD long 0.93834033, base lane (iso=False) -> close_side="sell"
    TP       : orderType=takeProfit, size=+0.75776766, reduceOnly=True,
               trigger={"isAbove": true,  "px": 60000.0}
    SL       : orderType=stop,       size=-0.75776766, reduceOnly=True,
               trigger={"isAbove": false, "px": 50000.0}

The SL's negative size derived the side "sell", which matched the close side,
so the guard refused a legitimate manual close.

These tests pin the corrected behaviour:
  - conditional protection orders (TP / SL / range / trigger) are NEVER
    counted as a pending close;
  - a GENUINE pending reduce-only close IS still counted, so the duplicate
    close protection survives;
  - a failed or rejected close leaves every existing protection untouched.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from plugins.trade.agents import x_bulk_agent as bulk  # noqa: E402


SYMBOL = "BTC-USD"
TP_OID = "9GaYbCsydHsdJbuyGWEp6oj8q3JsbNkEioFsfbyGFHzo"
SL_OID = "6rz3L8RJKAaaAduA9syP7G8mSTx4uSRA5YZjY5yz8adX"
PENDING_CLOSE_OID = "GENUINEPENDINGCLOSEORDER0000000000"


# --------------------------------------------------------------------------
# row builders - the shapes Bulk actually returns
# --------------------------------------------------------------------------
def tp_row(size: float = 0.75776766, iso: bool = False,
           oid: str = TP_OID) -> Dict[str, Any]:
    """A take-profit resting ABOVE the mark: size sign is POSITIVE."""
    return {
        "symbol": SYMBOL, "orderId": oid, "orderType": "takeProfit",
        "size": size, "originalSize": size,
        "reduceOnly": True, "iso": iso,
        "price": 60000.0,
        "trigger": {"isAbove": True, "px": 60000.0},
        "status": "resting",
    }


def sl_row(size: float = -0.75776766, iso: bool = False,
           oid: str = SL_OID) -> Dict[str, Any]:
    """A stop-loss resting BELOW the mark: size sign is NEGATIVE."""
    return {
        "symbol": SYMBOL, "orderId": oid, "orderType": "stop",
        "size": size, "originalSize": size,
        "reduceOnly": True, "iso": iso,
        "price": 50000.0,
        "trigger": {"isAbove": False, "px": 50000.0},
        "status": "resting",
    }


def pending_close_row(position_size: float = 0.93834, iso: bool = False,
                      oid: str = PENDING_CLOSE_OID) -> Dict[str, Any]:
    """A GENUINE pending close: an ordinary reduce-only LIMIT.

    Its size sign is the close side - negative for a long (selling out),
    positive for a short (buying back) - exactly like a resting entry order.
    This is what distinguishes it from a conditional, whose sign encodes the
    trigger leg instead.
    """
    close_size = -abs(position_size) if position_size > 0 else abs(position_size)
    return {
        "symbol": SYMBOL, "orderId": oid, "orderType": "limit",
        "size": close_size, "originalSize": close_size,
        "reduceOnly": True, "iso": iso,
        "price": 59000.0, "trigger": None,
        "status": "resting",
    }


def entry_limit_row(size: float = 0.41887134, iso: bool = False) -> Dict[str, Any]:
    """An ordinary (non reduce-only) entry limit. Never a close."""
    return {
        "symbol": SYMBOL, "orderId": "ENTRYLIMIT0000000000000000000000",
        "orderType": "limit", "size": size, "originalSize": size,
        "reduceOnly": False, "iso": iso,
        "price": 58778.37, "trigger": None, "status": "resting",
    }


def account(position_size: float, rows: List[Dict[str, Any]],
            iso: bool = False) -> Dict[str, Any]:
    return {
        "positions": [{"symbol": SYMBOL, "size": position_size, "iso": iso,
                       "price": 59185.30, "fairPrice": 59351.46}],
        "openOrders": rows,
    }


def close_side_for(position_size: float) -> str:
    return "buy" if position_size < 0 else "sell"


# --------------------------------------------------------------------------
# 1. the helper itself
# --------------------------------------------------------------------------
@pytest.mark.parametrize("row", [
    tp_row(), sl_row(),
    {"orderType": "range", "reduceOnly": True, "size": 0.5},
    {"orderType": "trigger", "reduceOnly": True, "size": 0.5},
])
def test_conditional_orders_are_recognised_as_protection(row: Dict[str, Any]) -> None:
    assert bulk._is_conditional_protection_order(row) is True


@pytest.mark.parametrize("row", [
    pending_close_row(), entry_limit_row(),
    {"orderType": "limit", "reduceOnly": True, "size": -1.0},
    {"orderType": "market", "reduceOnly": True, "size": -1.0},
])
def test_non_conditional_orders_are_not_protection(row: Dict[str, Any]) -> None:
    assert bulk._is_conditional_protection_order(row) is False


# --------------------------------------------------------------------------
# 2. the matrix: position side x protection present x pending close present
# --------------------------------------------------------------------------
LONG = 0.93834        # conforms to increment 0.00001 / 8 decimals
SHORT = -0.93834

PROTECTION_SETS = {
    "none": [],
    "tp_only": [tp_row()],
    "sl_only": [sl_row()],
    "both": [tp_row(), sl_row()],
}

POSITION_SIZES = {"long": LONG, "short": SHORT}


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("protection", ["none", "tp_only", "sl_only", "both"])
def test_protection_is_never_a_pending_close(side: str, protection: str) -> None:
    """No combination of TP/SL may trip the duplicate-close guard."""
    position_size = POSITION_SIZES[side]
    rows = PROTECTION_SETS[protection]
    acct = account(position_size, rows)
    pending = bulk._pending_close_orders(
        acct, SYMBOL, close_side_for(position_size), False)
    assert pending == [], (
        f"{side} position with {protection} must not be seen as a pending close"
    )


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("protection", ["none", "tp_only", "sl_only", "both"])
def test_a_genuine_pending_close_is_still_detected(side: str, protection: str) -> None:
    """The duplicate-close protection must survive the fix."""
    position_size = POSITION_SIZES[side]
    rows = PROTECTION_SETS[protection] + [pending_close_row(position_size)]
    acct = account(position_size, rows)
    pending = bulk._pending_close_orders(
        acct, SYMBOL, close_side_for(position_size), False)
    assert len(pending) == 1
    assert pending[0]["orderId"] == PENDING_CLOSE_OID
    assert pending[0]["orderType"] == "limit"


def test_a_non_reduce_only_entry_limit_is_not_a_pending_close() -> None:
    acct = account(LONG, [entry_limit_row()])
    pending = bulk._pending_close_orders(acct, SYMBOL, "sell", False)
    assert pending == []


def test_the_isolated_lane_is_respected() -> None:
    """A base-lane pending close does not block an isolated-lane close."""
    acct = account(LONG, [pending_close_row(LONG, iso=False)], iso=True)
    pending = bulk._pending_close_orders(acct, SYMBOL, "sell", True)
    assert pending == []
    pending_base = bulk._pending_close_orders(acct, SYMBOL, "sell", False)
    assert len(pending_base) == 1


def test_the_production_case_is_resolved() -> None:
    """The exact live rows that produced CLOSE_IN_PROGRESS in production."""
    acct = account(LONG, [tp_row(), sl_row()])
    pending = bulk._pending_close_orders(acct, SYMBOL, "sell", False)
    assert pending == []


# --------------------------------------------------------------------------
# 3. the live agent path: a protected position can be closed
# --------------------------------------------------------------------------
class _FakeNacl:
    """Stub the signing library so no key material is needed."""

    class signing:  # noqa: N801
        @staticmethod
        def SigningKey(seed):  # noqa: N802
            raise AssertionError("the guard must return before any signing happens")


def _creds() -> Dict[str, str]:
    return {
        "account": "amiroo",
        "account_pubkey": "HLJvg5N93qQRmYTGieywKayfp85fhu6xFzT531VhXV9D",
        "agent_private_key": "",
        "base_url": "https://mainnet-api1.bulk.trade/api/v1",
        "signature_domain": "",
    }


def _market() -> Dict[str, Any]:
    return {"symbol": SYMBOL, "sizeIncrement": 0.00001, "sizeDecimals": 8,
            "tickSize": 0.01, "minNotional": 50}


# 0.93834 conforms to increment 0.00001 and 8 decimals.


def _run_close(monkeypatch: pytest.MonkeyPatch, snapshot: Dict[str, Any],
               submit_result: Any = None) -> Dict[str, Any]:
    """Drive the real close routine against a mocked snapshot."""
    import base58  # type: ignore

    creds = _creds()
    creds["agent_private_key"] = base58.b58encode(bytes(range(32))).decode()
    calls: List[Any] = []

    def _submit(credentials, actions):
        calls.append(actions)
        if submit_result is not None:
            return submit_result
        raise AssertionError("submit must not be reached in this scenario")

    with bulk._close_guard_lock:
        bulk._close_guard.clear()
    monkeypatch.setattr(bulk, "_lookup_credentials", lambda _a: creds)
    monkeypatch.setattr(bulk, "_find_market", lambda _c, _s: _market())
    monkeypatch.setattr(bulk, "_live_account", lambda _c: snapshot)
    monkeypatch.setattr(bulk, "_validate_close_snapshot",
                        lambda _c, _a, _s: snapshot)
    monkeypatch.setattr(bulk, "_submit_order", _submit)
    try:
        response = bulk.execute({
            "operation": "close_position", "exchange": "bulk",
            "account": "amiroo", "symbol": SYMBOL, "side": "long",
        })
    finally:
        with bulk._close_guard_lock:
            bulk._close_guard.clear()
    return response, calls


def test_a_protected_long_position_is_not_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """With only TP/SL resting the guard must NOT raise CLOSE_IN_PROGRESS.

    The routine proceeds far enough to attempt the submission, which this
    test intercepts.
    """
    snapshot = account(LONG, [tp_row(), sl_row()])
    response, calls = _run_close(monkeypatch, snapshot, submit_result=None)
    assert "CLOSE_IN_PROGRESS" not in str(response)
    assert len(calls) == 1, "the close must be submitted"
    actions = calls[0]
    assert len(actions) == 1
    assert "m" in actions[0]
    assert actions[0]["m"]["r"] is True, "the close is reduce-only"
    assert actions[0]["m"]["b"] is False, "a long is closed by selling"


def test_a_genuine_pending_close_still_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = account(LONG, [tp_row(), sl_row(), pending_close_row(LONG)])
    response, calls = _run_close(monkeypatch, snapshot)
    assert "CLOSE_IN_PROGRESS" in str(response)
    assert calls == [], "no order may be submitted"


# --------------------------------------------------------------------------
# 4. a failed or rejected close leaves every protection untouched
# --------------------------------------------------------------------------
def test_a_rejected_close_leaves_protection_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rejected close must not cancel or re-place any protection."""
    snapshot = account(LONG, [tp_row(), sl_row()])
    rejected = {
        "status": "error",
        "response": {"type": "order", "data": {"statuses": [
            {"error": {"message": "notional 21.27 too small, < minimum 50"}}]}},
    }
    response, calls = _run_close(monkeypatch, snapshot, submit_result=rejected)
    assert "CLOSE_REJECTED" in str(response)
    submitted = calls
    # exactly one submission, and it is the close itself - no cancel action
    assert len(submitted) == 1
    actions = submitted[0]
    assert len(actions) == 1
    assert "m" in actions[0]
    assert "cx" not in actions[0]
    assert "tp" not in actions[0]
    assert "st" not in actions[0]


def test_a_blocked_close_submits_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard returns before the submission -> protection is untouched."""
    snapshot = account(LONG, [tp_row(), sl_row(), pending_close_row(LONG)])
    response, calls = _run_close(monkeypatch, snapshot)
    assert calls == []
    assert "CLOSE_IN_PROGRESS" in str(response)


# --------------------------------------------------------------------------
# 5. the signing architecture is untouched by this change
# --------------------------------------------------------------------------
MAIN = {"base_url": "https://mainnet-api1.bulk.trade/api/v1"}
TEST = {"base_url": "https://exchange-api.bulk.trade/api/v1"}


@pytest.mark.parametrize("actions,expected", [
    ([{"m": {"c": SYMBOL, "b": True, "sz": 0.1}}], "legacy"),
    ([{"l": {"c": SYMBOL, "b": True, "px": 1.0, "sz": 0.1}}], "legacy"),
    ([{"cx": {"c": SYMBOL, "oid": "1" * 32}}], "legacy"),
    ([{"cxa": {"c": [SYMBOL]}}], "legacy"),
    ([{"tp": {"c": SYMBOL, "d": False, "sz": 0.1, "tr": 2.0}}], "v4"),
    ([{"st": {"c": SYMBOL, "d": True, "sz": 0.1, "tr": 3.0}}], "v4"),
])
def test_mainnet_layouts_are_unchanged(actions: List[Mapping[str, Any]],
                                      expected: str) -> None:
    assert bulk._select_signing_layout(
        actions, bulk._signing_generation_for(MAIN)) == expected


@pytest.mark.parametrize("actions", [
    [{"m": {"c": SYMBOL, "b": True, "sz": 0.1}}],
    [{"l": {"c": SYMBOL, "b": True, "px": 1.0, "sz": 0.1}}],
    [{"tp": {"c": SYMBOL, "d": False, "sz": 0.1, "tr": 2.0}}],
    [{"st": {"c": SYMBOL, "d": True, "sz": 0.1, "tr": 3.0}}],
])
def test_testnet_layout_is_unchanged(actions: List[Mapping[str, Any]]) -> None:
    layout = bulk._select_signing_layout(
        actions, bulk._signing_generation_for(TEST))
    assert layout == "v12"
    assert bulk._signing_layout_envelope_version(layout) == 12


def test_the_close_path_still_uses_legacy_layout_for_a_plain_market_close() -> None:
    """A close is a plain reduce-only MARKET order -> Legacy on mainnet."""
    action = {"m": {"c": SYMBOL, "b": False, "sz": 0.1, "r": True, "i": False}}
    assert bulk._select_signing_layout(
        [action], bulk._signing_generation_for(MAIN)) == "legacy"
