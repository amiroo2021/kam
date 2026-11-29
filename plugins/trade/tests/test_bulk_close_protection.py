"""Phase 2 regression tests - post-close protection management for Bulk.

WHY THIS EXISTS

Bulk does NOT auto-remove a reduce-only conditional when the position it
protects is closed. Measured on testnet (2026-11-29): a take-profit resting
above a ZEC-USD long was still ``resting`` on the trigger book after the
long was closed - an ORPHAN. A fired orphan submits a reduce-only order
against a position that no longer exists.

A partial close has the mirror problem: the protection still covers the
OLD size, so it would close more than is left.

The rules these tests pin:

  - after a CONFIRMED FULL close, the orphaned protection of THAT position
    (same account, symbol and isolation lane) is removed;
  - after a CONFIRMED PARTIAL close, protection that covers more than the
    remaining position is resized to the remaining size, keeping its trigger
    price, its type and its trigger direction;
  - protection that already covers LESS than the remaining size is left
    alone - an intentionally partial protection is never silently increased;
  - a REJECTED, PENDING or AMBIGUOUS close leaves every protection
    untouched;
  - a reversal or a new position in the same lane means the old protection
    is NOT touched;
  - the protection-management outcome is reported SEPARATELY from the
    position-close outcome.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from plugins.trade.agents import x_bulk_agent as bulk  # noqa: E402


SYMBOL = "BTC-USD"
TP_OID = "TPORDER000000000000000000000000000000001"
SL_OID = "SLORDER000000000000000000000000000000002"


def tp_row(size: float, oid: str = TP_OID, iso: bool = False,
           px: float = 60000.0) -> Dict[str, Any]:
    return {
        "symbol": SYMBOL, "orderId": oid, "orderType": "takeProfit",
        "size": abs(size), "originalSize": abs(size),
        "reduceOnly": True, "iso": iso,
        "price": px, "trigger": {"isAbove": True, "px": px}, "status": "resting",
    }


def sl_row(size: float, oid: str = SL_OID, iso: bool = False,
           px: float = 50000.0) -> Dict[str, Any]:
    return {
        "symbol": SYMBOL, "orderId": oid, "orderType": "stop",
        "size": -abs(size), "originalSize": -abs(size),
        "reduceOnly": True, "iso": iso,
        "price": px, "trigger": {"isAbove": False, "px": px}, "status": "resting",
    }


def snapshot(position_size: float, rows: List[Dict[str, Any]],
             iso: bool = False) -> Dict[str, Any]:
    positions = []
    if position_size != 0:
        positions.append({"symbol": SYMBOL, "size": position_size, "iso": iso,
                          "price": 59185.30, "fairPrice": 59351.46})
    return {"positions": positions, "openOrders": rows}


def _market() -> Dict[str, Any]:
    return {"symbol": SYMBOL, "sizeIncrement": 0.00001, "sizeDecimals": 8,
            "tickSize": 0.01, "minNotional": 50}


def _creds() -> Dict[str, str]:
    import base58  # type: ignore
    return {
        "account": "amiroo",
        "account_pubkey": "HLJvg5N93qQRmYTGieywKayfp85fhu6xFzT531VhXV9D",
        "agent_private_key": base58.b58encode(bytes(range(32))).decode(),
        "base_url": "https://mainnet-api1.bulk.trade/api/v1",
        "signature_domain": "",
    }


# --------------------------------------------------------------------------
# 1. the plan
# --------------------------------------------------------------------------
def test_a_full_close_plans_a_removal() -> None:
    plan = bulk._post_close_protection_plan(
        {"tp": [tp_row(1.0)], "sl": [sl_row(1.0)]}, "long", bulk.Decimal("0"))
    assert len(plan) == 2
    assert {p["action"] for p in plan} == {"remove"}


def test_a_partial_close_plans_a_resize_when_the_protection_is_too_big() -> None:
    plan = bulk._post_close_protection_plan(
        {"tp": [tp_row(1.0)], "sl": []}, "long", bulk.Decimal("0.4"))
    assert len(plan) == 1
    assert plan[0]["action"] == "resize"
    assert plan[0]["new_size"] == bulk.Decimal("0.4")


def test_an_intentionally_partial_protection_is_never_increased() -> None:
    """A protection covering LESS than the remaining position is kept."""
    plan = bulk._post_close_protection_plan(
        {"tp": [tp_row(0.3)], "sl": []}, "long", bulk.Decimal("0.4"))
    assert len(plan) == 1
    assert plan[0]["action"] == "keep"


def test_a_protection_matching_the_remaining_size_is_kept() -> None:
    plan = bulk._post_close_protection_plan(
        {"tp": [tp_row(0.4)], "sl": []}, "long", bulk.Decimal("0.4"))
    assert plan[0]["action"] == "keep"


def test_no_protection_means_no_plan() -> None:
    assert bulk._post_close_protection_plan(
        {"tp": [], "sl": []}, "long", bulk.Decimal("0")) == []


# --------------------------------------------------------------------------
# 2. the execution
# --------------------------------------------------------------------------
def _run_plan(plan, responses: List[Any]) -> Dict[str, Any]:
    """Execute a plan against a scripted sequence of responses."""
    calls: List[Any] = []

    def _submit(credentials, actions):
        calls.append(actions)
        if responses:
            return responses.pop(0)
        return {"response": {"data": {"statuses": [{"cancelled": {"oid": "x"}}]}}}

    original = bulk._submit_order
    bulk._submit_order = _submit
    try:
        result: Dict[str, Any] = bulk._execute_post_close_protection(
            _creds(), "amiroo", SYMBOL, False, plan)
    finally:
        bulk._submit_order = original
    result["_calls"] = calls
    return result


def test_a_removal_cancels_the_exact_order_id() -> None:
    plan = bulk._post_close_protection_plan(
        {"tp": [tp_row(1.0)], "sl": []}, "long", bulk.Decimal("0"))
    result = _run_plan(plan, [{"response": {"data": {"statuses": [
        {"cancelled": {"oid": TP_OID}}]}}}])
    assert result["removed_order_ids"] == [TP_OID]
    assert result["ok"] is True
    calls = result["_calls"]
    assert len(calls) == 1
    assert calls[0] == [{"cx": {"c": SYMBOL, "oid": TP_OID}}]


def test_a_resize_cancels_then_replaces_with_the_same_trigger() -> None:
    plan = bulk._post_close_protection_plan(
        {"tp": [tp_row(1.0)], "sl": []}, "long", bulk.Decimal("0.4"))
    result = _run_plan(plan, [
        {"response": {"data": {"statuses": [{"cancelled": {"oid": TP_OID}}]}}},
        {"response": {"data": {"statuses": [{"resting": {"oid": "NEW"}}]}}},
    ])
    assert result["resized_order_ids"] == [TP_OID]
    assert result["ok"] is True
    calls = result["_calls"]
    assert len(calls) == 2
    # 1: cancel the old conditional
    assert calls[0] == [{"cx": {"c": SYMBOL, "oid": TP_OID}}]
    # 2: re-place at the remaining size, same type, same trigger price,
    #    same trigger direction
    replacement = calls[1][0]["tp"]
    assert replacement["c"] == SYMBOL
    assert replacement["tr"] == 60000.0
    assert replacement["d"] is True          # still triggers above
    assert abs(replacement["sz"] - 0.4) < 1e-9
    assert replacement["i"] is False


def test_a_resize_keeps_the_stop_loss_direction() -> None:
    plan = bulk._post_close_protection_plan(
        {"tp": [], "sl": [sl_row(1.0)]}, "long", bulk.Decimal("0.4"))
    result = _run_plan(plan, [
        {"response": {"data": {"statuses": [{"cancelled": {"oid": SL_OID}}]}}},
        {"response": {"data": {"statuses": [{"resting": {"oid": "NEW"}}]}}},
    ])
    assert result["ok"] is True
    replacement = result["_calls"][1][0]["st"]
    assert replacement["tr"] == 50000.0
    assert replacement["d"] is False          # still triggers below
    assert abs(replacement["sz"] - 0.4) < 1e-9


def test_a_failed_cancellation_never_replaces_the_protection() -> None:
    """If the cancel fails, the old protection is NOT replaced - the
    position keeps the protection it already had."""
    plan = bulk._post_close_protection_plan(
        {"tp": [tp_row(1.0)], "sl": []}, "long", bulk.Decimal("0.4"))
    result = _run_plan(plan, [
        {"response": {"data": {"statuses": [
            {"error": {"message": "notional too small"}}]}}},
    ])
    assert result["ok"] is False
    assert result["resized_order_ids"] == []
    assert result["failures"][0]["reason"] == "PROTECTION_CANCEL_REJECTED"
    assert len(result["_calls"]) == 1, "no replacement may be submitted"


def test_a_failed_replacement_is_reported_and_the_protection_is_restored() -> None:
    """The replacement was refused: the old conditional was already
    cancelled, so the protection is put BACK and the remaining exposure is
    reported explicitly."""
    plan = bulk._post_close_protection_plan(
        {"tp": [tp_row(1.0)], "sl": []}, "long", bulk.Decimal("0.4"))
    result = _run_plan(plan, [
        {"response": {"data": {"statuses": [{"cancelled": {"oid": TP_OID}}]}}},
        {"response": {"data": {"statuses": [
            {"error": {"message": "notional 21.27 too small"}}]}}},
        {"response": {"data": {"statuses": [{"resting": {"oid": "RESTORED"}}]}}},
    ])
    assert result["ok"] is False
    assert result["removed_order_ids"] == [TP_OID]
    assert result["resized_order_ids"] == []
    assert result["failures"][0]["reason"] == "PROTECTION_RESIZE_REJECTED"
    # The protection was restored, so the position is NOT left unprotected.
    assert result["failures"][0]["previous_protection_restored"] is True
    assert result["failures"][0]["position_unprotected"] is False
    # The restore is the third submission: cancel, refused replacement,
    # restore.
    assert len(result["_calls"]) == 3
    assert "tp" in result["_calls"][2][0]
    assert result["_calls"][2][0]["tp"]["tr"] == 60000.0


# --------------------------------------------------------------------------
# 3. the manager: reversal, stale rows, and the reported outcome
# --------------------------------------------------------------------------
def _manage(plan_protection, after_size, after_account,
            responses: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Drive the protection manager with the trigger book mocked.

    The trigger book (POST /account openOrders) is the AUTHORITATIVE source
    for the conditionals, so it is mocked explicitly - otherwise the real
    network would be queried.
    """
    calls: List[Any] = []

    def _submit(credentials, actions):
        calls.append(actions)
        if responses:
            return responses.pop(0)
        return {"response": {"data": {"statuses": [{"cancelled": {"oid": "x"}}]}}}

    def _conditional_orders(credentials):
        rows = []
        for bucket in ("tp", "sl"):
            rows.extend(plan_protection.get(bucket) or [])
        return rows

    original_submit = bulk._submit_order
    original_conditional = bulk._conditional_orders
    bulk._submit_order = _submit
    bulk._conditional_orders = _conditional_orders
    try:
        result: Dict[str, Any] = bulk._manage_protection_after_close(
            _creds(), "amiroo", SYMBOL, False, "long",
            plan_protection, after_size, after_account)
    finally:
        bulk._submit_order = original_submit
        bulk._conditional_orders = original_conditional
    result["_calls"] = calls
    return result


def test_a_full_close_removes_the_orphaned_protection() -> None:
    result = _manage(
        {"tp": [tp_row(1.0)], "sl": [sl_row(1.0)]},
        bulk.Decimal("0"),
        snapshot(0, [tp_row(1.0), sl_row(1.0)]))
    assert result["protection_status"] == "ok"
    assert set(result["protection_removed_order_ids"]) == {TP_OID, SL_OID}
    assert len(result["_calls"]) == 2


def test_a_reversal_leaves_the_protection_untouched() -> None:
    """The lane now holds a SHORT - the long was closed and a new position
    opened. The old protection must not be touched.

    The lane is revalidated with a FRESH read before any protection is
    modified, so a concurrent ladder fill that reversed the position is
    detected even when the close snapshot still showed the old side.
    """
    after = snapshot(-0.5, [tp_row(1.0)])
    original_live = bulk._live_account

    def _fresh(_credentials):
        return snapshot(-0.5, [tp_row(1.0)])

    bulk._live_account = _fresh
    try:
        result = _manage(
            {"tp": [tp_row(1.0)], "sl": []},
            bulk.Decimal("0"),
            after)
    finally:
        bulk._live_account = original_live
    assert result["protection_status"] == "skipped_reversal"
    assert result["_calls"] == []
    assert result["protection_removed_order_ids"] == []


def test_a_stale_row_that_is_already_gone_is_skipped() -> None:
    """The captured row is no longer resting on the trigger book.

    The trigger book is the authoritative source, so a protection that is
    not in it has already gone: nothing to do and nothing to report.
    """
    result = _manage(
        {"tp": [], "sl": []},       # the trigger book is empty
        bulk.Decimal("0"),
        snapshot(0, []))
    assert result["protection_status"] == "not_required"
    assert result["_calls"] == []
    assert result["protection_failures"] == []


def test_a_partial_close_resizes_the_protection() -> None:
    result = _manage(
        {"tp": [tp_row(1.0)], "sl": []},
        bulk.Decimal("0.4"),
        snapshot(0.4, [tp_row(1.0)]),
        responses=[{"response": {"data": {"statuses": [{"cancelled": {"oid": TP_OID}}]}}},
                   {"response": {"data": {"statuses": [{"resting": {"oid": "NEW"}}]}}}])
    assert result["protection_status"] == "ok"
    assert result["protection_resized_order_ids"] == [TP_OID]


def test_the_protection_outcome_is_reported_separately() -> None:
    """A protection failure must not be reported as a close failure."""
    result = _manage(
        {"tp": [tp_row(1.0)], "sl": []},
        bulk.Decimal("0"),
        snapshot(0, [tp_row(1.0)]),
        responses=[{"response": {"data": {"statuses": [
            {"error": {"message": "rejected"}}]}}}])
    assert result["protection_status"] == "failed"
    assert result["protection_failures"]
    assert "protection_note" in result


def test_no_protection_means_nothing_happens() -> None:
    result = _manage(
        {"tp": [], "sl": []},
        bulk.Decimal("0"),
        snapshot(0, []))
    assert result["protection_status"] == "not_required"
    assert result["_calls"] == []


# --------------------------------------------------------------------------
# 4. the live close path: a rejected close leaves protection untouched
# --------------------------------------------------------------------------
def _run_close(monkeypatch: pytest.MonkeyPatch, before, after, submit_result):
    creds = _creds()
    calls: List[Any] = []

    def _submit(credentials, actions):
        calls.append(actions)
        return submit_result

    with bulk._close_guard_lock:
        bulk._close_guard.clear()
    monkeypatch.setattr(bulk, "_lookup_credentials", lambda _a: creds)
    monkeypatch.setattr(bulk, "_find_market", lambda _c, _s: _market())
    monkeypatch.setattr(bulk, "_live_account", lambda _c: before)
    monkeypatch.setattr(bulk, "_validate_close_snapshot", lambda _c, _a, _s: before)
    monkeypatch.setattr(bulk, "_submit_order", _submit)
    try:
        response = bulk.execute({
            "operation": "close_position", "exchange": "bulk",
            "account": "amiroo", "symbol": SYMBOL, "side": "long"})
    finally:
        with bulk._close_guard_lock:
            bulk._close_guard.clear()
    return response, calls


def test_a_rejected_close_leaves_protection_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    before = snapshot(0.93834, [tp_row(0.93834), sl_row(0.93834)])
    rejected = {"response": {"data": {"statuses": [
        {"error": {"message": "notional 21.27 too small, < minimum 50"}}]}}}
    response, calls = _run_close(monkeypatch, before, before, rejected)
    assert "CLOSE_REJECTED" in str(response)
    assert len(calls) == 1, "only the close itself may be submitted"
    assert "cx" not in calls[0][0], "no protection may be cancelled"


def test_a_cancelled_close_leaves_protection_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    before = snapshot(0.93834, [tp_row(0.93834), sl_row(0.93834)])
    cancelled = {"response": {"data": {"statuses": [{"cancelledIoc": {"oid": "x"}}]}}}
    response, calls = _run_close(monkeypatch, before, before, cancelled)
    assert "CLOSE_CANCELLED" in str(response)
    assert len(calls) == 1
    assert "cx" not in calls[0][0]


def test_the_protection_is_never_cancelled_before_the_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """The close is submitted FIRST; the protection is only touched after a
    CONFIRMED close."""
    before = snapshot(0.93834, [tp_row(0.93834), sl_row(0.93834)])
    pending = {"response": {"data": {"statuses": [{"working": {"oid": "x"}}]}}}
    response, calls = _run_close(monkeypatch, before, before, pending)
    assert len(calls) == 1
    assert "m" in calls[0][0]
    assert "cx" not in calls[0][0]
    assert "tp" not in calls[0][0]
    assert "st" not in calls[0][0]


# --------------------------------------------------------------------------
# 5. the signing architecture is untouched
# --------------------------------------------------------------------------
MAIN = {"base_url": "https://mainnet-api1.bulk.trade/api/v1"}
TEST = {"base_url": "https://exchange-api.bulk.trade/api/v1"}


def test_a_protection_order_is_signed_with_v4_on_mainnet() -> None:
    """The orphan removal is a plain cancel (Legacy); the replacement
    conditional is a V4 batch."""
    cancel = {"cx": {"c": SYMBOL, "oid": TP_OID}}
    assert bulk._select_signing_layout(
        [cancel], bulk._signing_generation_for(MAIN)) == "legacy"
    conditional = {"tp": {"c": SYMBOL, "d": True, "sz": 0.4, "tr": 60000.0,
                          "lim": None, "i": False}}
    assert bulk._select_signing_layout(
        [conditional], bulk._signing_generation_for(MAIN)) == "v4"


def test_testnet_still_signs_v12() -> None:
    conditional = {"tp": {"c": SYMBOL, "d": True, "sz": 0.4, "tr": 60000.0,
                          "lim": None, "i": False}}
    layout = bulk._select_signing_layout(
        [conditional], bulk._signing_generation_for(TEST))
    assert layout == "v12"
    assert bulk._signing_layout_envelope_version(layout) == 12
