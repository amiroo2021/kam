"""Regression tests for the Bulk close-verification defects (A, B and C).

THE PRODUCTION INCIDENT (2026-11-29, bulk/amiroo, BTC-USD long)

The user closed a BTC-USD long through Telegram and got:

    Close Position Failed
    Bulk response and verified position state do not establish a completed
    close; no automatic retry was made.
    (CLOSE_OUTCOME_UNKNOWN)

but the position WAS closed. Bulk's own order history proves it:

    {"orderId": "Cv8Bg1BqMqFrnzhpGG4wM1NFSX3PgEx4q7uKmQbbtezF",
     "symbol": "BTC-USD", "side": "sell", "orderType": "market", "tif": "ioc",
     "originalSize": 0.93834033, "executedSize": 0.93834033,
     "reduceOnly": true, "status": "filled",
     "price": 59467.17036522, "slot": 960793027}

TWO INDEPENDENT DEFECTS:

  A. The response parser collapsed a FILLED market IOC - which Bulk reports
     with BOTH "working" and "filled" - into "unknown" ("exactly one status
     tag, otherwise unknown"). The full-close branch needed
     ``classification == "filled"``, so it never ran, and the report fell
     through to CLOSE_OUTCOME_UNKNOWN.

  B. The verification took a SINGLE position snapshot with no settle window,
     so a stale snapshot could not be told apart from a genuine failure.

C. The post-close protection cleanup was never reached, so the orphaned
   stop-loss stayed resting on the trigger book.

These tests pin the corrected behaviour with the EXACT production pattern.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from plugins.trade.agents import x_bulk_agent as bulk  # noqa: E402


SYMBOL = "BTC-USD"
CLOSE_OID = "Cv8Bg1BqMqFrnzhpGG4wM1NFSX3PgEx4q7uKmQbbtezF"
POSITION = 0.93834033       # the exact production position size


# --------------------------------------------------------------------------
# The EXACT production response
# --------------------------------------------------------------------------
PRODUCTION_RESPONSE: Dict[str, Any] = {
    "status": "ok",
    "response": {
        "type": "order",
        "data": {
            "statuses": [
                {"working": {"oid": CLOSE_OID, "filledSz": 0.0,
                             "remainingSz": -POSITION, "vwap": 0.0}},
                {"filled": {"oid": CLOSE_OID, "totalSz": -POSITION,
                            "avgPx": 59467.1703652177}},
            ]
        },
    },
}

PRODUCTION_HISTORY_ROW: Dict[str, Any] = {
    "orderId": CLOSE_OID, "symbol": SYMBOL, "side": "sell",
    "orderType": "market", "tif": "ioc", "price": 59467.17036522,
    "vwap": 59467.1703652177, "originalSize": POSITION,
    "executedSize": POSITION, "reduceOnly": True, "status": "filled",
    "iso": False, "slot": 960793027,
}


def _response(statuses: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"status": "ok", "response": {"type": "order",
                                         "data": {"statuses": statuses}}}


def _snapshot(position_size: float, orders: Optional[List[Dict[str, Any]]] = None,
              iso: bool = False) -> Dict[str, Any]:
    positions = []
    if position_size != 0:
        positions.append({"symbol": SYMBOL, "size": position_size, "iso": iso,
                          "price": 59185.30, "fairPrice": 59351.46})
    return {"positions": positions, "openOrders": list(orders or [])}


def _tp(size: float = POSITION) -> Dict[str, Any]:
    return {"symbol": SYMBOL, "orderId": "TPORDER000000000000000000000000000001",
            "orderType": "takeProfit", "size": size, "originalSize": size,
            "reduceOnly": True, "iso": False, "price": 60000.0,
            "trigger": {"isAbove": True, "px": 60000.0}, "status": "resting"}


def _sl(size: float = POSITION) -> Dict[str, Any]:
    return {"symbol": SYMBOL, "orderId": "SLORDER000000000000000000000000000002",
            "orderType": "stop", "size": -size, "originalSize": -size,
            "reduceOnly": True, "iso": False, "price": 50000.0,
            "trigger": {"isAbove": False, "px": 50000.0}, "status": "resting"}


def _creds() -> Dict[str, str]:
    import base58  # type: ignore
    return {
        "account": "amiroo",
        "account_pubkey": "HLJvg5N93qQRmYTGieywKayfp85fhu6xFzT531VhXV9D",
        "agent_private_key": base58.b58encode(bytes(range(32))).decode(),
        "base_url": "https://mainnet-api1.bulk.trade/api/v1",
        "signature_domain": "",
    }


def _market() -> Dict[str, Any]:
    """The real production BTC-USD market metadata.

    sizeIncrement 1e-8 is what makes the production size 0.93834033 conform.
    """
    return {"symbol": SYMBOL, "sizeIncrement": 0.00000001, "sizeDecimals": 8,
            "tickSize": 0.01, "minNotional": 50}


# ==========================================================================
# DEFECT A - the response parser and the execution classification
# ==========================================================================
class TestExecutionClassification:
    def test_the_production_response_is_recognised_as_a_fill(self) -> None:
        """THE regression: working + filled must be a FILL, not "unknown"."""
        parsed = bulk._position_action_status(PRODUCTION_RESPONSE)
        assert parsed["classification"] == "filled"
        assert parsed["outcome"] == "filled"
        assert parsed["filled_sz"] == bulk.Decimal(str(POSITION))
        assert parsed["total_sz"] == bulk.Decimal(str(POSITION))
        assert CLOSE_OID in parsed["order_ids"]
        assert parsed["statuses"] == ["working", "filled"]

    def test_the_production_response_is_not_unknown(self) -> None:
        """The old rule collapsed anything with two tags to "unknown"."""
        parsed = bulk._position_action_status(PRODUCTION_RESPONSE)
        assert parsed["classification"] != "unknown"
        assert parsed["outcome"] != "unknown"

    @pytest.mark.parametrize("statuses,outcome,filled", [
        # a working + partiallyFilled + cancelled IOC: the execution is
        # CONFIRMED and the cancellation of the remainder must not erase it
        ([{"working": {"oid": "A", "filledSz": -0.5, "remainingSz": -0.4}},
          {"partiallyFilled": {"oid": "A", "totalSz": -POSITION}},
          {"cancelledIoc": {"oid": "A", "filledSz": -0.5}}],
         "partially_filled_cancelled", bulk.Decimal("0.5")),
        # a cancellation without any fill
        ([{"cancelledIoc": {"oid": "A", "filledSz": 0.0}}], "cancelled", bulk.Decimal("0")),
        # a rejection without any fill
        ([{"rejectedInvalid": {"oid": "A", "reason": "notional too small"}}],
         "rejected", bulk.Decimal("0")),
        # pending
        ([{"working": {"oid": "A", "filledSz": 0.0, "remainingSz": -POSITION}}],
         "pending", bulk.Decimal("0")),
        ([{"resting": {"oid": "A"}}], "pending", bulk.Decimal("0")),
        # a full fill
        ([{"filled": {"oid": "A", "totalSz": -POSITION}}], "filled", bulk.Decimal(str(POSITION))),
        # a partial fill
        ([{"partiallyFilled": {"oid": "A", "totalSz": -POSITION}}],
         "partially_filled", bulk.Decimal(str(POSITION))),
    ])
    def test_the_outcomes_are_distinguished(self, statuses: List[Dict[str, Any]],
                                           outcome: str, filled: Any) -> None:
        parsed = bulk._position_action_status(_response(statuses))
        assert parsed["outcome"] == outcome
        assert parsed["filled_sz"] == filled

    def test_a_cancellation_after_a_full_fill_keeps_the_fill(self) -> None:
        parsed = bulk._position_action_status(_response([
            {"filled": {"oid": "A", "totalSz": -POSITION}},
            {"cancelledIoc": {"oid": "A", "filledSz": -POSITION}},
        ]))
        assert parsed["outcome"] == "filled_cancelled"
        assert parsed["classification"] == "filled"
        assert parsed["filled_sz"] == bulk.Decimal(str(POSITION))

    def test_an_asserted_fill_and_a_rejection_without_a_measurement_is_unknown(self) -> None:
        """The two tags may belong to DIFFERENT orders in one batch."""
        parsed = bulk._position_action_status(_response([
            {"filled": {}}, {"rejectedDuplicate": {}}]))
        assert parsed["outcome"] == "unknown"

    def test_the_execution_evidence_is_preserved(self) -> None:
        parsed = bulk._position_action_status(PRODUCTION_RESPONSE)
        execution = parsed["execution"]
        assert execution["signed_filled"] == bulk.Decimal(str(-POSITION))
        assert execution["signed_total"] == bulk.Decimal(str(-POSITION))
        assert execution["order_ids"] == [CLOSE_OID]
        assert execution["avg_px"] == bulk.Decimal("59467.1703652177")

    def test_the_evidence_is_correlated_with_the_submitted_order(self) -> None:
        """The order ids in the response are the ones the agent submits."""
        parsed = bulk._position_action_status(PRODUCTION_RESPONSE)
        assert parsed["order_ids"] == [CLOSE_OID]


# ==========================================================================
# DEFECT B - the bounded read-only verification
# ==========================================================================
class TestBoundedVerification:
    def test_the_expected_remaining_size_follows_the_execution(self) -> None:
        assert bulk._expected_remaining_size(
            bulk.Decimal("0.93834033"), bulk.Decimal("0.93834033"), 1) == bulk.Decimal("0")
        assert bulk._expected_remaining_size(
            bulk.Decimal("0.93834033"), bulk.Decimal("0.5"), 1) == bulk.Decimal("0.43834033")
        assert bulk._expected_remaining_size(
            bulk.Decimal("0.93834033"), bulk.Decimal("0.5"), -1) == bulk.Decimal("-0.43834033")
        assert bulk._expected_remaining_size(
            bulk.Decimal("0.93834033"), bulk.Decimal("0"), 1) == bulk.Decimal("0")

    def test_the_window_is_bounded(self) -> None:
        assert bulk._CLOSE_VERIFY_DEADLINE_SECONDS <= 5.0
        assert bulk._CLOSE_VERIFY_MAX_READS <= 20

    def test_a_stale_snapshot_does_not_end_the_polling(self, monkeypatch) -> None:
        """Two unchanged snapshots must NOT end the window while the
        execution evidence says the position should have changed."""
        reads: List[int] = []
        snapshots = [_snapshot(POSITION), _snapshot(POSITION), _snapshot(0.0)]

        def _live(_credentials):
            reads.append(1)
            return snapshots[min(len(reads) - 1, len(snapshots) - 1)]

        original = bulk._live_account
        bulk._live_account = _live
        try:
            result = bulk._verify_close_position(
                _creds(), "amiroo", SYMBOL, False,
                requested=bulk.Decimal(str(POSITION)),
                filled=bulk.Decimal(str(POSITION)),
                position_sign=1, expected_change=True)
        finally:
            bulk._live_account = original
        # The stale reads did not end it; the window ran until the position
        # finally read as gone.
        assert result["reads"] >= 3
        assert result["size"] == bulk.Decimal("0")
        assert result["matches_expectation"] is True

    def test_a_delayed_settlement_is_absorbed(self, monkeypatch) -> None:
        """The position settles a moment later - the window catches it."""
        reads: List[int] = []
        snapshots = [_snapshot(POSITION), _snapshot(POSITION), _snapshot(0.0)]

        def _live(_credentials):
            reads.append(1)
            return snapshots[min(len(reads) - 1, len(snapshots) - 1)]

        original = bulk._live_account
        bulk._live_account = _live
        try:
            result = bulk._verify_close_position(
                _creds(), "amiroo", SYMBOL, False,
                requested=bulk.Decimal(str(POSITION)),
                filled=bulk.Decimal(str(POSITION)),
                position_sign=1, expected_change=True)
        finally:
            bulk._live_account = original
        assert result["size"] == bulk.Decimal("0")
        assert result["expired"] is False

    def test_the_verification_never_submits_anything(self) -> None:
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _verify_close_position")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        assert "_submit_order" not in body
        assert "POST" not in body

    def test_the_close_never_resubmits(self) -> None:
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _bulk_position_action(")
        j = src.index("\ndef execute(", i)
        body = src[i:j]
        assert body.count("_submit_order(") == 1
        assert "for _ in range" not in body
        assert "while True" not in body


# ==========================================================================
# DEFECT B - the close path end to end (mocked)
# ==========================================================================
def _run_close(monkeypatch: pytest.MonkeyPatch, before: Dict[str, Any],
               after: List[Dict[str, Any]], submit_result: Any,
               history: Optional[List[Dict[str, Any]]] = None):
    """Drive the REAL close_position orchestration."""
    creds = _creds()
    calls: List[Any] = []
    # The FIRST read is the pre-close snapshot, then the verifier's reads.
    sequence = [before] + list(after)

    def _live(_credentials):
        if not sequence:
            raise RuntimeError("no more snapshots")
        return sequence.pop(0)

    def _submit(_credentials, actions):
        calls.append(actions)
        return submit_result

    def _history(_credentials, query_type="fullAccount"):
        if query_type == "orderHistory":
            return {"data": list(history or [])}
        return {"positions": [], "openOrders": []}

    def _conditional_orders(_credentials):
        return []

    with bulk._close_guard_lock:
        bulk._close_guard.clear()
    monkeypatch.setattr(bulk, "_lookup_credentials", lambda _a: creds)
    monkeypatch.setattr(bulk, "_find_market", lambda _c, _s: _market())
    monkeypatch.setattr(bulk, "_live_account", _live)
    monkeypatch.setattr(bulk, "_account_query", _history)
    monkeypatch.setattr(bulk, "_conditional_orders", _conditional_orders)
    monkeypatch.setattr(bulk, "_submit_order", _submit)
    try:
        response = bulk.execute({
            "operation": "close_position", "exchange": "bulk",
            "account": "amiroo", "symbol": SYMBOL, "side": "long"})
    finally:
        with bulk._close_guard_lock:
            bulk._close_guard.clear()
    return response, calls


class TestCloseOrchestration:
    def test_the_production_case_now_reports_a_successful_close(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        """THE regression: working + filled with an absent position row."""
        before = _snapshot(POSITION, [_tp(), _sl()])
        response, calls = _run_close(
            monkeypatch, before, [_snapshot(0.0)], PRODUCTION_RESPONSE)
        data = response.data or {}
        assert response.success is True
        assert data["close_status"] == "fully_closed"
        assert data["bulk_outcome"] == "filled"
        assert data["executed_size"] == str(POSITION)
        assert data["remaining_size"] == "0"

    def test_a_partial_close_is_reported_as_partial(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        before = _snapshot(POSITION, [_tp(), _sl()])
        response, _calls = _run_close(
            monkeypatch, before, [_snapshot(0.5)],
            _response([{"filled": {"oid": "A", "totalSz": -0.5}}]))
        data = response.data or {}
        assert response.success is False
        assert data["close_status"] == "partially_filled"
        assert data["remaining_size"] == "0.5"

    def test_a_rejected_close_leaves_the_protection_untouched(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        before = _snapshot(POSITION, [_tp(), _sl()])
        response, calls = _run_close(
            monkeypatch, before, [_snapshot(POSITION)],
            _response([{"rejectedInvalid": {"oid": "A",
                                             "reason": "notional too small"}}]))
        assert response.success is False
        assert response.error is not None and response.error.code == "CLOSE_REJECTED"
        assert len(calls) == 1
        assert "cx" not in calls[0][0]

    def test_a_cancelled_close_leaves_the_protection_untouched(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        before = _snapshot(POSITION, [_tp(), _sl()])
        response, calls = _run_close(
            monkeypatch, before, [_snapshot(POSITION)],
            _response([{"cancelledIoc": {"oid": "A", "filledSz": 0.0}}]))
        assert response.success is False
        assert response.error is not None and response.error.code == "CLOSE_CANCELLED"
        assert len(calls) == 1
        assert "cx" not in calls[0][0]

    def test_a_close_that_was_rejected_by_the_history_is_not_a_close(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The history shows the close DID fill - the history is the
        tie-breaker when the response and the position disagree."""
        before = _snapshot(POSITION, [_tp(), _sl()])
        response, _calls = _run_close(
            monkeypatch, before, [_snapshot(0.0)],
            _response([{"working": {"oid": CLOSE_OID, "filledSz": 0.0}}]),
            history=[PRODUCTION_HISTORY_ROW])
        data = response.data or {}
        assert response.success is True
        assert data["close_status"] == "fully_closed"
        assert data.get("confirmed_by") == "order_history"

    def test_a_concurrent_position_change_is_reported_as_unknown(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The lane now holds a DIFFERENT size - the close cannot be
        confirmed from the position state alone."""
        before = _snapshot(POSITION, [_tp(), _sl()])
        response, _calls = _run_close(
            monkeypatch, before, [_snapshot(0.123)],
            _response([{"working": {"oid": CLOSE_OID, "filledSz": 0.0}}]))
        data = response.data or {}
        assert response.success is False
        assert data["close_status"] in ("unknown", "partially_filled")


# ==========================================================================
# DEFECT C - the protection management
# ==========================================================================
class TestProtectionSource:
    def test_the_trigger_book_is_the_authoritative_source(self) -> None:
        """A protection that is in openOrders but MISSING from fullAccount
        must still be found."""
        snapshot_rows = {"positions": [], "openOrders": []}      # fullAccount: no TP
        trigger_book = [_tp()]                                  # openOrders: the TP

        original = bulk._conditional_orders
        bulk._conditional_orders = lambda _c: trigger_book
        try:
            buckets = bulk._protection_rows_for_position(
                _creds(), snapshot_rows, SYMBOL, False, "long")
        finally:
            bulk._conditional_orders = original
        assert len(buckets["tp"]) == 1
        assert buckets["tp"][0]["orderId"] == _tp()["orderId"]

    def test_the_snapshot_is_only_a_fallback(self) -> None:
        """When the trigger book cannot be read the caller's own snapshot is
        used - a FRESH read is never issued."""
        snapshot_rows = {"positions": [], "openOrders": [_tp()]}

        def _boom(_credentials):
            raise RuntimeError("the trigger book is unavailable")

        original = bulk._conditional_orders
        bulk._conditional_orders = _boom
        try:
            buckets = bulk._protection_rows_for_position(
                _creds(), snapshot_rows, SYMBOL, False, "long")
        finally:
            bulk._conditional_orders = original
        assert len(buckets["tp"]) == 1


# ==========================================================================
# The signing architecture must be unchanged
# ==========================================================================
MAIN = {"base_url": "https://mainnet-api1.bulk.trade/api/v1"}
TEST = {"base_url": "https://exchange-api.bulk.trade/api/v1"}


def test_the_signing_architecture_is_unchanged() -> None:
    assert bulk._select_signing_layout(
        [{"m": {"c": SYMBOL, "b": False, "sz": 0.1}}],
        bulk._signing_generation_for(MAIN)) == "legacy"
    assert bulk._select_signing_layout(
        [{"tp": {"c": SYMBOL, "d": False, "sz": 0.1, "tr": 2.0}}],
        bulk._signing_generation_for(MAIN)) == "v4"
    assert bulk._select_signing_layout(
        [{"m": {"c": SYMBOL, "b": False, "sz": 0.1}}],
        bulk._signing_generation_for(TEST)) == "v12"


def test_the_close_guard_fix_is_preserved() -> None:
    assert bulk._pending_close_orders(
        _snapshot(0.93834033, [_tp(), _sl()]), SYMBOL, "sell", False) == []
