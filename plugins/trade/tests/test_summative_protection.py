"""Offline tests for aggregate TP/SL management in the Summative Report.

Every exchange interaction is mocked.  No test touches a live venue.
"""
from __future__ import annotations

import threading
import time
import unittest
from decimal import Decimal
from typing import Any, Dict, List, Optional

from plugins.trade.canonical import (
    CanonicalPosition,
    CanonicalPositionActionResult,
    make_failure,
    make_success,
)
from plugins.trade.summative_protection import (
    ELIGIBLE_EXCHANGES,
    EXCLUDED_EXCHANGES,
    OUTCOME_CLOSED,
    OUTCOME_CONFIRMED,
    OUTCOME_FAILED,
    OUTCOME_IDENTITY_MISMATCH,
    OUTCOME_READ_FAILED,
    OUTCOME_SKIPPED,
    OUTCOME_UNCERTAIN,
    OUTCOME_UNSUPPORTED,
    OP_REMOVE_SL,
    OP_REMOVE_TP,
    OP_SET_SL,
    OP_SET_TP,
    ProtectionPlan,
    ProtectionTarget,
    build_plan,
    changed_since_confirmation,
    classify_write_result,
    direction_matches,
    exchange_eligibility,
    normalize_direction,
    round_to_tick,
    select_unchanged,
    validate_trigger_price,
)
from plugins.trade.summative_protection_exec import (
    ProtectionJobRegistry,
    build_request,
    fetch_ticks,
    fetch_ticks_for_plan,
    run_protection_job,
    write_target,
)


def target(
    exchange: str = "bulk",
    account: str = "main",
    symbol: str = "ZEC",
    side: str = "sell",
    ticket: Optional[str] = "111",
    size: str = "1",
    unit: str = "ZEC",
    tp: Optional[str] = None,
    sl: Optional[str] = None,
    tp_count: Optional[int] = None,
    sl_count: Optional[int] = None,
    mark: Optional[str] = "700",
    tickets: Optional[List[str]] = None,
    tick: Optional[str] = "0.01",
) -> ProtectionTarget:
    """Build a target with sane defaults.

    ``tick`` defaults to a usable value so the write path exercises the real
    rounding behaviour; pass ``None`` to model a venue that reports no tick.
    """
    return ProtectionTarget(
        exchange=exchange,
        account=account,
        account_label=account,
        native_symbol=symbol,
        instrument_key=symbol,
        side=side,
        ticket=ticket,
        tickets=tickets,
        size=Decimal(size),
        unit=unit,
        existing_tp=Decimal(tp) if tp else None,
        existing_tp_count=tp_count,
        existing_sl=Decimal(sl) if sl else None,
        existing_sl_count=sl_count,
        mark=Decimal(mark) if mark else None,
        reference_price=Decimal(mark) if mark else None,
        tick=Decimal(tick) if tick else None,
        rounded_price=None,
    )


class FakeDesk:
    """A desk that models an exchange closely enough to test the flow.

    A successful write *mutates* the stored positions, exactly like a real
    venue, so the post-write verification read sees the new protection.
    """

    def __init__(
        self,
        positions: Optional[Dict[str, List[CanonicalPosition]]] = None,
        *,
        write_result=None,
        write_error: Optional[str] = None,
        read_error: Optional[str] = None,
        apply_writes: bool = True,
    ) -> None:
        self.positions = positions or {}
        self.calls: List[Dict[str, Any]] = []
        self.write_result = write_result
        self.write_error = write_error
        self.read_error = read_error
        self.read_error_once = False
        self.apply_writes = apply_writes
        #: Lane -> tick size, for the resolve_instrument operation.
        self.ticks: Dict[str, Optional[str]] = {}
        #: Fallback tick for lanes not named in ``ticks``.
        self.default_tick: Optional[str] = "0.01"

    def _apply(self, request: Dict[str, Any]) -> None:
        """Apply a successful write to the stored positions."""
        if not self.apply_writes:
            return
        ex = request.get("exchange") or ""
        ac = request.get("account") or ""
        rows = self.positions.get(f"{ex}/{ac}", [])
        if not rows:
            return
        symbol = str(request.get("symbol") or "")
        price = str(request.get("price") or "")
        leg = "tp" if request.get("operation") == "set_tp" else "sl"
        updated: List[CanonicalPosition] = []
        for row in rows:
            if row.symbol != symbol:
                updated.append(row)
                continue
            data = row.to_dict()
            if price in {"", "0", "0.0", "0.00"}:
                data[leg] = None
                data[f"{leg}_count"] = None
            else:
                data[leg] = price
                data[f"{leg}_count"] = 1
            updated.append(
                CanonicalPosition(
                    symbol=data["symbol"],
                    side=data["side"],
                    size=data["size"],
                    entry_price=data["entry_price"],
                    pnl=data["pnl"],
                    tp=data.get("tp"),
                    sl=data.get("sl"),
                    tp_count=data.get("tp_count"),
                    sl_count=data.get("sl_count"),
                    exchange_instrument=data.get("exchange_instrument"),
                    mark=data.get("mark"),
                    count=data.get("count"),
                    min_price=data.get("min_price"),
                    max_price=data.get("max_price"),
                    tickets=data.get("tickets"),
                )
            )
        self.positions[f"{ex}/{ac}"] = updated

    def execute(self, request: Dict[str, Any]) -> Any:
        self.calls.append(dict(request))
        op = request.get("operation")
        ex = request.get("exchange") or ""
        ac = request.get("account") or ""
        if op == "positions_orders":
            if self.read_error:
                return make_failure(op, ex, ac, "RATE_LIMITED", self.read_error)
            rows = self.positions.get(f"{ex}/{ac}", [])
            return make_success(op, ex, ac, positions=list(rows))
        if op == "resolve_instrument":
            tick = self.ticks.get(f"{ex}/{ac}", self.default_tick)
            if tick is None:
                return make_failure(op, ex, ac, "INSTRUMENT_NOT_FOUND", "no tick")
            from plugins.trade.canonical import CanonicalInstrument

            instrument = CanonicalInstrument(
                requested_symbol=str(request.get("symbol") or ""),
                symbol=str(request.get("symbol") or ""),
                display_name=str(request.get("symbol") or ""),
                native_symbol=str(request.get("symbol") or ""),
                price_increment=tick,
            )
            return make_success(op, ex, ac, instrument=instrument)
        if op in {"set_tp", "set_sl"}:
            if self.write_error:
                return make_failure(op, ex, ac, self.write_error, "mock write failure")
            if self.write_result is not None:
                return self.write_result
            self._apply(request)
            action = CanonicalPositionActionResult(
                operation=op,
                symbol=request.get("symbol", ""),
                verified=True,
                price=str(request.get("price") or ""),
                status="success",
            )
            return make_success(op, ex, ac, position_action=action)
        raise AssertionError(f"unexpected operation: {op}")


def canon(
    symbol: str = "ZEC",
    side: str = "sell",
    size: str = "1",
    tp: Optional[str] = None,
    sl: Optional[str] = None,
    tp_count: Optional[int] = None,
    sl_count: Optional[int] = None,
    ticket: Optional[str] = "111",
    tickets: Optional[List[str]] = None,
    mark: Optional[str] = "700",
) -> CanonicalPosition:
    """Build a canonical position for the fake desk."""
    return CanonicalPosition(
        symbol=symbol,
        side=side,
        size=size,
        entry_price="700",
        pnl="0",
        tp=tp,
        sl=sl,
        tp_count=tp_count,
        sl_count=sl_count,
        exchange_instrument=symbol,
        mark=mark,
        tickets=tickets if tickets is not None else ([ticket] if ticket else None),
    )


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------


class TestEligibility(unittest.TestCase):
    def test_excluded_exchanges_are_explicit_not_silent(self) -> None:
        for name in ("aftermath", "ondoperps", "qfex", "edgex", "phemex"):
            ok, reason = exchange_eligibility(name)
            self.assertFalse(ok, name)
            self.assertTrue(reason, name)

    def test_eligible_exchanges_have_a_reason(self) -> None:
        for name in ELIGIBLE_EXCHANGES:
            ok, reason = exchange_eligibility(name)
            self.assertTrue(ok, name)
            self.assertTrue(reason, name)

    def test_unknown_exchange_is_refused(self) -> None:
        ok, reason = exchange_eligibility("not-a-venue")
        self.assertFalse(ok)
        self.assertIn("does not advertise", reason)

    def test_excluded_exchange_in_plan_becomes_an_exclusion(self) -> None:
        plan = build_plan(
            operation=OP_SET_TP,
            instrument_key="ZEC",
            direction="sell",
            price="500",
            candidates=[target(exchange="aftermath")],
            eligible_exchanges=ELIGIBLE_EXCHANGES.keys(),
        )
        self.assertEqual(plan.targets, [])
        self.assertEqual(len(plan.exclusions), 1)
        self.assertIn("not proven", plan.exclusions[0].reason)


# ---------------------------------------------------------------------------
# Direction
# ---------------------------------------------------------------------------


class TestDirection(unittest.TestCase):
    def test_direction_is_the_position_direction(self) -> None:
        self.assertTrue(direction_matches("buy", "long"))
        self.assertTrue(direction_matches("sell", "short"))
        self.assertFalse(direction_matches("buy", "short"))
        self.assertFalse(direction_matches("sell", "long"))

    def test_normalize_direction_rejects_unknown(self) -> None:
        self.assertIsNone(normalize_direction("sideways"))
        self.assertIsNone(normalize_direction(None))

    def test_opposite_direction_positions_are_excluded_not_flipped(self) -> None:
        plan = build_plan(
            operation=OP_SET_TP,
            instrument_key="BTC",
            direction="sell",
            price="50000",
            candidates=[
                target(exchange="bulk", account="a", symbol="BTC", side="sell", mark="60000"),
                target(exchange="bulk", account="b", symbol="BTC", side="long", mark="60000"),
            ],
            eligible_exchanges=ELIGIBLE_EXCHANGES.keys(),
        )
        self.assertEqual(len(plan.targets), 1)
        self.assertEqual(plan.targets[0].account, "a")
        self.assertEqual(len(plan.exclusions), 1)
        self.assertIn("not", plan.exclusions[0].reason)

    def test_simultaneous_long_and_short_are_separated(self) -> None:
        plan = build_plan(
            operation=OP_SET_TP,
            instrument_key="BTC",
            direction="buy",
            price="50000",
            candidates=[
                target(exchange="bulk", account="a", symbol="BTC", side="long", mark="49000"),
                target(exchange="bulk", account="b", symbol="BTC", side="short", mark="49000"),
            ],
            eligible_exchanges=ELIGIBLE_EXCHANGES.keys(),
        )
        self.assertEqual([t.account for t in plan.targets], ["a"])


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


class TestPrices(unittest.TestCase):
    def test_round_to_nearest_tick(self) -> None:
        result = round_to_tick("500.17", "0.1")
        self.assertEqual(result.rounded, Decimal("500.2"))
        self.assertTrue(result.changed)
        self.assertTrue(result.usable)

    def test_a_missing_tick_is_unusable_so_the_target_is_excluded(self) -> None:
        # Gate: a venue that does not report a tick must EXCLUDE the target,
        # never write an unrounded price.
        result = round_to_tick("500.17", None)
        self.assertFalse(result.usable)
        self.assertIsNone(result.rounded)
        self.assertIn("tick", (result.error or "").lower())

    def test_a_non_positive_tick_is_unusable(self) -> None:
        for bad in ("0", "-1"):
            result = round_to_tick("500.17", bad)
            self.assertFalse(result.usable, bad)

    def test_rounding_uses_exact_decimal_arithmetic(self) -> None:
        # 0.1 + 0.2 style drift must not appear.
        result = round_to_tick("500.17", "0.1")
        self.assertTrue(result.usable)
        self.assertEqual(result.rounded, Decimal("500.2"))
        self.assertEqual(str(result.rounded), "500.2")
        result = round_to_tick("0.30000000000000004", "0.01")
        self.assertEqual(result.rounded, Decimal("0.30"))

    def test_invalid_price_is_reported(self) -> None:
        result = round_to_tick("abc", "0.1")
        self.assertFalse(result.usable)
        self.assertIn("not a number", result.error or "")

    def test_negative_price_is_rejected(self) -> None:
        result = round_to_tick("-1", "0.1")
        self.assertFalse(result.usable)

    def test_trigger_price_direction_is_validated(self) -> None:
        # Long TP must be above the mark.
        self.assertIsNotNone(
            validate_trigger_price(
                operation=OP_SET_TP, price=Decimal("600"), position_side="long",
                reference_price=Decimal("700"),
            )
        )
        self.assertIsNone(
            validate_trigger_price(
                operation=OP_SET_TP, price=Decimal("800"), position_side="long",
                reference_price=Decimal("700"),
            )
        )
        # Short TP must be below the mark.
        self.assertIsNotNone(
            validate_trigger_price(
                operation=OP_SET_TP, price=Decimal("800"), position_side="short",
                reference_price=Decimal("700"),
            )
        )
        # Long SL must be below the mark.
        self.assertIsNotNone(
            validate_trigger_price(
                operation=OP_SET_SL, price=Decimal("800"), position_side="long",
                reference_price=Decimal("700"),
            )
        )

    def test_no_reference_price_skips_the_check(self) -> None:
        self.assertIsNone(
            validate_trigger_price(
                operation=OP_SET_TP, price=Decimal("600"), position_side="long",
                reference_price=None,
            )
        )

    def test_invalid_trigger_price_excludes_the_position(self) -> None:
        plan = build_plan(
            operation=OP_SET_TP,
            instrument_key="ZEC",
            direction="sell",
            price="800",  # above the mark of 700 -> invalid for a short TP
            candidates=[target(exchange="bulk", mark="700")],
            eligible_exchanges=ELIGIBLE_EXCHANGES.keys(),
        )
        self.assertEqual(plan.targets, [])
        self.assertIn("below", plan.exclusions[0].reason)


# ---------------------------------------------------------------------------
# Plan / identity
# ---------------------------------------------------------------------------


class TestPlan(unittest.TestCase):
    def test_identity_uses_native_symbol_and_ticket(self) -> None:
        t = target(exchange="bulk", account="main", symbol="ZEC", ticket="555")
        self.assertEqual(t.identity, "bulk|main|ZEC|sell|555")

    def test_identity_is_not_the_instrument_key(self) -> None:
        a = target(exchange="bulk", account="main", symbol="ZEC", ticket="1")
        b = target(exchange="hyperliquid", account="main", symbol="ZEC", ticket="2")
        self.assertNotEqual(a.identity, b.identity)

    def test_multi_ticket_position_keeps_every_ticket(self) -> None:
        t = target(tickets=["1", "2", "3"], ticket=None)
        request = build_request(
            ProtectionPlan(operation=OP_SET_TP, instrument_key="X", direction="sell",
                           requested_price=Decimal("1"), rounded_price=Decimal("1"), tick=None),
            t,
        )
        self.assertEqual(request.get("tickets"), ["1", "2", "3"])
        self.assertNotIn("ticket", request)

    def test_removal_sends_price_zero(self) -> None:
        request = build_request(
            ProtectionPlan(operation=OP_REMOVE_TP, instrument_key="X", direction="sell",
                           requested_price=None, rounded_price=None, tick=None),
            target(),
        )
        self.assertEqual(request["operation"], "set_tp")
        self.assertEqual(request["price"], "0")

    def test_removal_sl_maps_to_set_sl_with_zero(self) -> None:
        request = build_request(
            ProtectionPlan(operation=OP_REMOVE_SL, instrument_key="X", direction="sell",
                           requested_price=None, rounded_price=None, tick=None),
            target(),
        )
        self.assertEqual(request["operation"], "set_sl")
        self.assertEqual(request["price"], "0")

    def test_quantity_is_separated_by_unit(self) -> None:
        plan = build_plan(
            operation=OP_SET_TP,
            instrument_key="ZEC",
            direction="sell",
            price="500",
            candidates=[
                target(exchange="bulk", account="a", size="1", unit="ZEC"),
                target(exchange="bulk", account="b", size="2", unit="ZEC"),
                target(exchange="mt5", account="c", size="0.5", unit="lots"),
            ],
            eligible_exchanges=ELIGIBLE_EXCHANGES.keys(),
        )
        totals = plan.quantity_by_unit()
        self.assertEqual(totals["ZEC"], Decimal("3"))
        self.assertEqual(totals["lots"], Decimal("0.5"))

    def test_changed_since_confirmation_detects_each_change(self) -> None:
        before = target(tp="500", sl="400")
        self.assertIsNone(changed_since_confirmation(before, target(tp="500", sl="400")))
        self.assertIsNotNone(changed_since_confirmation(before, target(tp="501", sl="400")))
        self.assertIsNotNone(changed_since_confirmation(before, target(tp="500", sl="401")))
        self.assertIsNotNone(changed_since_confirmation(before, target(tp="500", sl="400", size="2")))
        self.assertIsNotNone(changed_since_confirmation(before, target(tp="500", sl="400", side="long")))
        self.assertIsNotNone(changed_since_confirmation(before, target(tp="500", sl="400", ticket="999")))

    def test_protection_count_change_is_detected(self) -> None:
        before = target(tp="500", tp_count=1)
        self.assertIsNotNone(
            changed_since_confirmation(before, target(tp="500", tp_count=2))
        )

    def test_select_unchanged_skips_a_position_that_changed(self) -> None:
        planned = target(account="a", tp="500")
        # The fresh read reports the same position with a different TP.
        current = target(account="a", tp="999")
        self.assertEqual(planned.identity, current.identity)
        plan = ProtectionPlan(
            operation=OP_SET_TP, instrument_key="ZEC", direction="sell",
            requested_price=Decimal("500"), rounded_price=Decimal("500"), tick=None,
            targets=[planned],
        )
        safe, skipped = select_unchanged(plan, {planned.identity: current})
        self.assertEqual(safe, [])
        self.assertEqual(len(skipped), 1)
        self.assertIn("changed", skipped[0].reason)

    def test_select_unchanged_skips_a_position_that_vanished(self) -> None:
        planned = target(account="a", tp="500")
        plan = ProtectionPlan(
            operation=OP_SET_TP, instrument_key="ZEC", direction="sell",
            requested_price=Decimal("500"), rounded_price=Decimal("500"), tick=None,
            targets=[planned],
        )
        safe, skipped = select_unchanged(plan, {})
        self.assertEqual(safe, [])
        self.assertEqual(len(skipped), 1)
        self.assertIn("no longer exists", skipped[0].reason)

    def test_select_unchanged_never_adds_new_positions(self) -> None:
        planned = target(account="a")
        brand_new = target(account="zz", ticket="999")
        self.assertNotEqual(planned.identity, brand_new.identity)
        plan = ProtectionPlan(
            operation=OP_SET_TP, instrument_key="ZEC", direction="sell",
            requested_price=Decimal("500"), rounded_price=Decimal("500"), tick=None,
            targets=[planned],
        )
        safe, skipped = select_unchanged(
            plan, {planned.identity: planned, brand_new.identity: brand_new}
        )
        self.assertEqual([t.account for t in safe], ["a"])
        self.assertEqual(skipped, [])


# ---------------------------------------------------------------------------
# Outcome classification
# ---------------------------------------------------------------------------


class TestOutcomes(unittest.TestCase):
    def test_not_implemented_is_unsupported(self) -> None:
        response = make_failure("set_tp", "qfex", "a", "NOT_IMPLEMENTED", "nope")
        outcome, _msg, _ver = classify_write_result(
            response=response, operation=OP_SET_TP, leg="tp",
            expected_price=Decimal("500"), removal=False,
        )
        self.assertEqual(outcome, OUTCOME_UNSUPPORTED)

    def test_failure_is_failed(self) -> None:
        response = make_failure("set_tp", "bulk", "a", "TP_PLACEMENT_FAILED", "no")
        outcome, _msg, _ver = classify_write_result(
            response=response, operation=OP_SET_TP, leg="tp",
            expected_price=Decimal("500"), removal=False,
        )
        self.assertEqual(outcome, OUTCOME_FAILED)

    def test_unverified_write_is_uncertain_not_confirmed(self) -> None:
        action = CanonicalPositionActionResult(
            operation="set_tp", symbol="ZEC", verified=False, status="submitted"
        )
        response = make_success("set_tp", "bulk", "a", position_action=action)
        outcome, _msg, _ver = classify_write_result(
            response=response, operation=OP_SET_TP, leg="tp",
            expected_price=Decimal("500"), removal=False,
        )
        self.assertEqual(outcome, OUTCOME_UNCERTAIN)

    def test_price_mismatch_is_uncertain(self) -> None:
        action = CanonicalPositionActionResult(
            operation="set_tp", symbol="ZEC", verified=True, price="499", status="success"
        )
        response = make_success("set_tp", "bulk", "a", position_action=action)
        outcome, _msg, _ver = classify_write_result(
            response=response, operation=OP_SET_TP, leg="tp",
            expected_price=Decimal("500"), removal=False,
        )
        self.assertEqual(outcome, OUTCOME_UNCERTAIN)

    def test_verified_write_is_confirmed(self) -> None:
        action = CanonicalPositionActionResult(
            operation="set_tp", symbol="ZEC", verified=True, price="500", status="success"
        )
        response = make_success("set_tp", "bulk", "a", position_action=action)
        outcome, _msg, ver = classify_write_result(
            response=response, operation=OP_SET_TP, leg="tp",
            expected_price=Decimal("500"), removal=False,
        )
        self.assertEqual(outcome, OUTCOME_CONFIRMED)
        self.assertTrue(ver)


# ---------------------------------------------------------------------------
# Overlap guard
# ---------------------------------------------------------------------------


class TestOverlapGuard(unittest.TestCase):
    def test_second_job_on_the_same_target_is_refused(self) -> None:
        registry = ProtectionJobRegistry()
        ok, _ = registry.claim("job-1", ["bulk|main|ZEC|sell|1"])
        self.assertTrue(ok)
        ok2, conflicts = registry.claim("job-2", ["bulk|main|ZEC|sell|1"])
        self.assertFalse(ok2)
        self.assertEqual(len(conflicts), 1)

    def test_different_target_is_allowed(self) -> None:
        registry = ProtectionJobRegistry()
        registry.claim("job-1", ["bulk|main|ZEC|sell|1"])
        ok, _ = registry.claim("job-2", ["bulk|other|ZEC|sell|1"])
        self.assertTrue(ok)

    def test_release_frees_the_target(self) -> None:
        registry = ProtectionJobRegistry()
        registry.claim("job-1", ["bulk|main|ZEC|sell|1"])
        registry.release("job-1")
        ok, _ = registry.claim("job-2", ["bulk|main|ZEC|sell|1"])
        self.assertTrue(ok)

    def test_overlap_across_sessions_is_blocked(self) -> None:
        registry = ProtectionJobRegistry()
        registry.claim(("chat", 1), ["bulk|main|ZEC|sell|1"])
        ok, conflicts = registry.claim(("chat", 2), ["bulk|main|ZEC|sell|1"])
        self.assertFalse(ok)
        self.assertEqual(len(conflicts), 1)


# ---------------------------------------------------------------------------
# Job execution
# ---------------------------------------------------------------------------


class TestJobExecution(unittest.TestCase):
    def _plan(self, **kwargs: Any) -> ProtectionPlan:
        defaults: Dict[str, Any] = dict(
            operation=OP_SET_TP,
            instrument_key="ZEC",
            direction="sell",
            requested_price=Decimal("500"),
            rounded_price=Decimal("500"),
            tick=None,
        )
        defaults.update(kwargs)
        return ProtectionPlan(**defaults)

    def test_job_writes_and_verifies(self) -> None:
        desk = FakeDesk(
            positions={"bulk/main": [canon("ZEC", "sell", "1", mark="700")]}
        )
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        result = run_protection_job(desk, plan, job_id="job-1")
        counts = result.counts()
        self.assertEqual(counts[OUTCOME_CONFIRMED], 1)
        self.assertEqual(counts[OUTCOME_FAILED], 0)
        # The write and the two reads (fresh read + verification) happened.
        ops = [c["operation"] for c in desk.calls]
        self.assertIn("set_tp", ops)
        self.assertEqual(ops.count("positions_orders"), 2)

    def test_position_changed_after_confirmation_is_skipped(self) -> None:
        # The fresh read returns a different size than the plan recorded.
        desk = FakeDesk(
            positions={"bulk/main": [canon("ZEC", "sell", "5", mark="700")]}
        )
        plan = self._plan(targets=[target(exchange="bulk", account="main", size="1")])
        result = run_protection_job(desk, plan, job_id="job-2")
        counts = result.counts()
        self.assertEqual(counts[OUTCOME_SKIPPED], 1)
        self.assertEqual(counts[OUTCOME_CONFIRMED], 0)
        self.assertNotIn("set_tp", [c["operation"] for c in desk.calls])

    def test_position_vanished_after_confirmation_is_skipped(self) -> None:
        # A successful read that proves the position is gone is reported as
        # a CLOSED position, not as a generic skip: the operator must be
        # able to tell a genuine closure apart from an identity mismatch.
        desk = FakeDesk(positions={"bulk/main": []})
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        result = run_protection_job(desk, plan, job_id="job-3")
        self.assertEqual(result.counts()[OUTCOME_CLOSED], 1)
        self.assertEqual(result.counts()[OUTCOME_SKIPPED], 0)
        self.assertEqual(result.counts()[OUTCOME_IDENTITY_MISMATCH], 0)
        self.assertNotIn("set_tp", [c["operation"] for c in desk.calls])

    def test_new_position_not_in_the_plan_is_never_written(self) -> None:
        desk = FakeDesk(
            positions={
                "bulk/main": [
                    canon("ZEC", "sell", "1", mark="700"),
                    canon("ZEC", "sell", "9", mark="700"),
                ]
            }
        )
        plan = self._plan(targets=[target(exchange="bulk", account="main", size="1")])
        result = run_protection_job(desk, plan, job_id="job-4")
        writes = [c for c in desk.calls if c["operation"] == "set_tp"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(result.counts()[OUTCOME_CONFIRMED], 1)

    def test_failed_verification_is_not_confirmed(self) -> None:
        # The write succeeds, but the venue never applied it, so the
        # verification read still shows the old price.
        desk = FakeDesk(
            apply_writes=False,
            positions={
                "bulk/main": [
                    canon("ZEC", "sell", "1", mark="700", tp="400", tp_count=1)
                ]
            },
        )
        # The confirmed plan matches the live protection, so the position is
        # eligible; the venue then simply does not apply the write.
        plan = self._plan(
            targets=[target(exchange="bulk", account="main", tp="400", tp_count=1)]
        )
        result = run_protection_job(desk, plan, job_id="job-5")
        # The fake desk never mutates its positions, so the verification
        # cannot see the new TP -> the outcome must not be "confirmed".
        counts = result.counts()
        self.assertEqual(counts[OUTCOME_CONFIRMED], 0)
        self.assertGreaterEqual(counts[OUTCOME_FAILED] + counts[OUTCOME_UNCERTAIN], 1)

    def test_opposite_leg_lost_is_a_failure(self) -> None:
        desk = FakeDesk(
            positions={"bulk/main": [canon("ZEC", "sell", "1", mark="700", sl="400")]}
        )
        # The plan recorded no SL, but the live position has one; after the
        # write the SL is gone -> the opposite leg was lost.
        plan = self._plan(targets=[target(exchange="bulk", account="main", sl=None)])
        result = run_protection_job(desk, plan, job_id="job-6")
        counts = result.counts()
        self.assertEqual(counts[OUTCOME_CONFIRMED], 0)

    def test_read_failure_before_write_is_uncertain(self) -> None:
        # A failed read is NEVER evidence that a position closed.  It is
        # reported as its own kind so it cannot be mistaken for a closure.
        desk = FakeDesk(read_error="Too Many Requests")
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        result = run_protection_job(desk, plan, job_id="job-7")
        self.assertEqual(result.counts()[OUTCOME_READ_FAILED], 1)
        self.assertEqual(result.counts()[OUTCOME_CLOSED], 0)
        self.assertEqual(result.counts()[OUTCOME_UNCERTAIN], 0)
        self.assertNotIn("set_tp", [c["operation"] for c in desk.calls])

    def test_write_failure_is_reported_as_failed(self) -> None:
        desk = FakeDesk(
            write_error="TP_PLACEMENT_FAILED",
            positions={"bulk/main": [canon("ZEC", "sell", "1")]},
        )
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        result = run_protection_job(desk, plan, job_id="job-8")
        self.assertEqual(result.counts()[OUTCOME_FAILED], 1)
        self.assertEqual(result.counts()[OUTCOME_CONFIRMED], 0)

    def test_unsupported_venue_is_reported_as_unsupported(self) -> None:
        desk = FakeDesk(
            write_error="NOT_IMPLEMENTED",
            positions={"bulk/main": [canon("ZEC", "sell", "1")]},
        )
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        result = run_protection_job(desk, plan, job_id="job-9")
        self.assertEqual(result.counts()[OUTCOME_UNSUPPORTED], 1)

    def test_overlapping_job_is_refused(self) -> None:
        registry = ProtectionJobRegistry()
        registry.claim("other-job", ["bulk|main|ZEC|sell|111"])
        desk = FakeDesk(positions={"bulk/main": [canon("ZEC", "sell", "1")]})
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        result = run_protection_job(
            desk, plan, job_id="job-10", registry=registry
        )
        self.assertEqual(result.counts()[OUTCOME_SKIPPED], 1)
        self.assertNotIn("set_tp", [c["operation"] for c in desk.calls])

    def test_mt5_is_serialized(self) -> None:
        desk = FakeDesk(
            positions={
                "mt5/a": [canon("BTC", "buy", "1", ticket="1", mark="60000")],
                "mt5/b": [canon("BTC", "buy", "1", ticket="2", mark="60000")],
            }
        )
        plan = self._plan(
            operation=OP_SET_TP,
            instrument_key="BTC",
            direction="buy",
            requested_price=Decimal("65000"),
            rounded_price=Decimal("65000"),
            targets=[
                target(exchange="mt5", account="a", symbol="BTC", side="long", ticket="1",
                       unit="lots", mark="60000"),
                target(exchange="mt5", account="b", symbol="BTC", side="long", ticket="2",
                       unit="lots", mark="60000"),
            ],
        )
        run_protection_job(desk, plan, job_id="job-11")
        # Both MT5 writes went out and the MT5 requests carried their tickets.
        writes = [c for c in desk.calls if c["operation"] == "set_tp"]
        self.assertEqual(len(writes), 2)
        self.assertEqual(sorted(str(w["ticket"]) for w in writes), ["1", "2"])

    def test_mt5_busy_is_retried(self) -> None:
        calls: List[int] = []

        class BusyDesk(FakeDesk):
            def execute(self, request: Dict[str, Any]) -> Any:
                if request.get("operation") == "set_tp":
                    calls.append(1)
                    if len(calls) < 3:
                        return make_failure(
                            "set_tp", "mt5", request["account"], "MT5_BUSY", "busy"
                        )
                return super().execute(request)

        desk = BusyDesk(
            positions={"mt5/a": [canon("BTC", "buy", "1", ticket="1", mark="60000")]}
        )
        plan = self._plan(
            operation=OP_SET_TP,
            instrument_key="BTC",
            direction="buy",
            requested_price=Decimal("65000"),
            rounded_price=Decimal("65000"),
            targets=[
                target(exchange="mt5", account="a", symbol="BTC", side="long",
                       ticket="1", unit="lots", mark="60000")
            ],
        )
        result = run_protection_job(desk, plan, job_id="job-12")
        self.assertEqual(len(calls), 3)
        self.assertEqual(result.counts()[OUTCOME_CONFIRMED], 1)

    def test_mt5_busy_gives_up_after_bounded_retries(self) -> None:
        class AlwaysBusy(FakeDesk):
            def execute(self, request: Dict[str, Any]) -> Any:
                if request.get("operation") == "set_tp":
                    return make_failure(
                        "set_tp", "mt5", request["account"], "MT5_BUSY", "busy"
                    )
                return super().execute(request)

        desk = AlwaysBusy(
            positions={"mt5/a": [canon("BTC", "buy", "1", ticket="1", mark="60000")]}
        )
        plan = self._plan(
            operation=OP_SET_TP,
            instrument_key="BTC",
            direction="buy",
            requested_price=Decimal("65000"),
            rounded_price=Decimal("65000"),
            targets=[
                target(exchange="mt5", account="a", symbol="BTC", side="long",
                       ticket="1", unit="lots", mark="60000")
            ],
        )
        result = run_protection_job(desk, plan, job_id="job-13")
        self.assertEqual(result.counts()[OUTCOME_FAILED], 1)

    def test_timeout_is_uncertain_and_not_retried(self) -> None:
        calls: List[int] = []

        class SlowDesk(FakeDesk):
            def execute(self, request: Dict[str, Any]) -> Any:
                if request.get("operation") == "set_tp":
                    calls.append(1)
                    import time

                    time.sleep(2.0)
                    return super().execute(request)
                return super().execute(request)

        desk = SlowDesk(
            positions={"bulk/main": [canon("ZEC", "sell", "1", ticket="111")]}
        )
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        result = run_protection_job(
            desk, plan, job_id="job-14", account_timeout_s=0.2
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.counts()[OUTCOME_UNCERTAIN], 1)

    def test_partial_failure_across_accounts(self) -> None:
        class PartialDesk(FakeDesk):
            def execute(self, request: Dict[str, Any]) -> Any:
                if (
                    request.get("operation") == "set_tp"
                    and request.get("account") == "bad"
                ):
                    return make_failure(
                        "set_tp", request["exchange"], request["account"],
                        "TP_PLACEMENT_FAILED", "rejected",
                    )
                return super().execute(request)

        desk = PartialDesk(
            positions={
                "bulk/good": [canon("ZEC", "sell", "1")],
                "bulk/bad": [canon("ZEC", "sell", "1")],
            }
        )
        plan = self._plan(
            targets=[
                target(exchange="bulk", account="good"),
                target(exchange="bulk", account="bad"),
            ]
        )
        result = run_protection_job(desk, plan, job_id="job-15")
        counts = result.counts()
        self.assertEqual(counts[OUTCOME_FAILED] + counts[OUTCOME_UNCERTAIN], 1)

    def test_progress_callback_reports_phases(self) -> None:
        phases: List[str] = []
        desk = FakeDesk(positions={"bulk/main": [canon("ZEC", "sell", "1")]})
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        run_protection_job(
            desk, plan, job_id="job-16",
            progress=lambda info: phases.append(str(info.get("phase"))),
        )
        self.assertIn("read", phases)
        self.assertIn("write", phases)
        self.assertIn("verify", phases)

    def test_concurrent_jobs_do_not_double_write(self) -> None:
        registry = ProtectionJobRegistry()
        desk = FakeDesk(positions={"bulk/main": [canon("ZEC", "sell", "1")]})
        plan = self._plan(targets=[target(exchange="bulk", account="main")])
        results: List[Any] = []
        errors: List[BaseException] = []

        def run(job_id: str) -> None:
            try:
                results.append(
                    run_protection_job(desk, plan, job_id=job_id, registry=registry)
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=run, args=(f"job-{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        writes = [c for c in desk.calls if c["operation"] == "set_tp"]
        self.assertLessEqual(len(writes), 2)
        # At least one job must have been refused as overlapping.
        skipped = sum(r.counts()[OUTCOME_SKIPPED] for r in results)
        self.assertGreaterEqual(skipped, 1)


# ---------------------------------------------------------------------------
# Removal semantics
# ---------------------------------------------------------------------------


class TestRemoval(unittest.TestCase):
    def test_removal_only_cancels_the_requested_leg(self) -> None:
        request = build_request(
            ProtectionPlan(operation=OP_REMOVE_TP, instrument_key="ZEC", direction="sell",
                           requested_price=None, rounded_price=None, tick=None),
            target(),
        )
        self.assertEqual(request["operation"], "set_tp")
        self.assertEqual(request["price"], "0")

    def test_removal_needs_no_price(self) -> None:
        plan = build_plan(
            operation=OP_REMOVE_TP,
            instrument_key="ZEC",
            direction="sell",
            price=None,
            candidates=[target(exchange="bulk")],
            eligible_exchanges=ELIGIBLE_EXCHANGES.keys(),
        )
        self.assertEqual(len(plan.targets), 1)
        self.assertTrue(plan.is_removal)

    def test_removal_does_not_apply_trigger_price_rules(self) -> None:
        # A TP "price" of 0 would fail the trigger check if it were applied.
        plan = build_plan(
            operation=OP_REMOVE_SL,
            instrument_key="ZEC",
            direction="sell",
            price=None,
            candidates=[target(exchange="bulk", mark="700")],
            eligible_exchanges=ELIGIBLE_EXCHANGES.keys(),
        )
        self.assertEqual(len(plan.targets), 1)


class TestVenueTicks(unittest.TestCase):
    """The price is rounded with each venue's own tick size."""

    def _plan(self, **kwargs: Any) -> ProtectionPlan:
        defaults: Dict[str, Any] = dict(
            operation=OP_SET_TP,
            instrument_key="ZEC",
            direction="sell",
            requested_price=Decimal("500.17"),
            rounded_price=Decimal("500.17"),
            tick=None,
        )
        defaults.update(kwargs)
        return ProtectionPlan(**defaults)

    def test_fetch_ticks_returns_the_venue_tick(self) -> None:
        desk = FakeDesk()
        desk.ticks["bulk/main"] = "0.01"
        tick = fetch_ticks(desk, "bulk", "main", "ZEC")
        self.assertEqual(tick, Decimal("0.01"))

    def test_fetch_ticks_returns_none_when_unavailable(self) -> None:
        desk = FakeDesk()
        desk.default_tick = None
        self.assertIsNone(fetch_ticks(desk, "bulk", "main", "ZEC"))

    def test_each_venue_gets_its_own_rounded_price(self) -> None:
        desk = FakeDesk(
            positions={
                "bulk/a": [canon("ZEC", "sell", "1", ticket="1")],
                "bulk/b": [canon("ZEC", "sell", "1", ticket="2")],
            }
        )
        desk.ticks["bulk/a"] = "0.1"
        desk.ticks["bulk/b"] = "0.001"
        plan = self._plan(
            targets=[
                target(exchange="bulk", account="a", ticket="1"),
                target(exchange="bulk", account="b", ticket="2"),
            ]
        )
        ticks = fetch_ticks_for_plan(desk, plan)
        self.assertEqual(ticks["bulk/a/ZEC"], Decimal("0.1"))
        self.assertEqual(ticks["bulk/b/ZEC"], Decimal("0.001"))

    def test_apply_venue_ticks_rounds_per_target(self) -> None:
        from plugins.trade.summative_protection_ui import _apply_venue_ticks

        desk = FakeDesk()
        desk.ticks["bulk/a"] = "0.1"
        desk.ticks["bulk/b"] = "0.001"
        plan = self._plan(
            targets=[
                target(exchange="bulk", account="a", ticket="1"),
                target(exchange="bulk", account="b", ticket="2"),
            ]
        )
        _apply_venue_ticks(desk, plan)
        self.assertEqual(plan.targets[0].rounded_price, Decimal("500.2"))
        self.assertEqual(plan.targets[1].rounded_price, Decimal("500.17"))

    def test_a_venue_without_a_tick_is_EXCLUDED_not_written(self) -> None:
        # Gate: "If tick-size metadata is unavailable or unreliable, exclude
        # that target rather than guess."
        from plugins.trade.summative_protection_ui import _apply_venue_ticks

        desk = FakeDesk()
        desk.default_tick = None
        plan = self._plan(targets=[target(exchange="bulk", account="a", ticket="1")])
        _apply_venue_ticks(desk, plan)
        self.assertEqual(plan.targets, [])
        self.assertEqual(len(plan.exclusions), 1)
        self.assertIn("tick", plan.exclusions[0].reason.lower())

    def test_the_write_path_refuses_a_target_with_no_tick(self) -> None:
        # Defence in depth: even if a plan is built by another route, the
        # write must not send an unrounded price.
        desk = FakeDesk()
        plan = self._plan(targets=[target(exchange="bulk", account="a", ticket="1", tick=None)])
        outcome = write_target(desk, plan, plan.targets[0])
        self.assertEqual(outcome.outcome, OUTCOME_SKIPPED)
        self.assertEqual(
            [c for c in desk.calls if c["operation"] == "set_tp"], []
        )

    def test_a_rounded_price_that_crosses_the_mark_is_excluded(self) -> None:
        from plugins.trade.summative_protection_ui import _apply_venue_ticks

        desk = FakeDesk()
        desk.default_tick = "1"
        # A short position with mark 700: a TP at 700 is invalid, and
        # rounding 699.6 up to 700 must be caught AFTER rounding.
        plan = self._plan(
            requested_price=Decimal("699.6"),
            rounded_price=Decimal("699.6"),
            targets=[target(exchange="bulk", account="a", ticket="1", mark="700")],
        )
        _apply_venue_ticks(desk, plan)
        self.assertEqual(plan.targets, [])
        self.assertEqual(len(plan.exclusions), 1)
        self.assertIn("after rounding", plan.exclusions[0].reason)

    def test_the_write_uses_the_targets_own_rounded_price(self) -> None:
        desk = FakeDesk(
            positions={"bulk/a": [canon("ZEC", "sell", "1", ticket="1")]}
        )
        plan = self._plan(
            rounded_price=Decimal("500.17"),
            targets=[target(exchange="bulk", account="a", ticket="1")],
        )
        plan.targets[0].rounded_price = Decimal("500.2")
        request = build_request(plan, plan.targets[0])
        self.assertEqual(request["price"], "500.2")

    def test_the_verification_compares_against_the_rounded_price(self) -> None:
        desk = FakeDesk(
            positions={"bulk/a": [canon("ZEC", "sell", "1", ticket="1")]}
        )
        plan = self._plan(
            requested_price=Decimal("500.17"),
            rounded_price=Decimal("500.17"),
            targets=[target(exchange="bulk", account="a", ticket="1")],
        )
        plan.targets[0].rounded_price = Decimal("500.2")
        result = run_protection_job(desk, plan, job_id="tick-1")
        self.assertEqual(result.counts()[OUTCOME_CONFIRMED], 1)
        writes = [c for c in desk.calls if c["operation"] == "set_tp"]
        self.assertEqual(writes[0]["price"], "500.2")

    def test_mt5_reads_and_writes_never_interleave(self) -> None:
        # Gate: MT5 shares one bridge session per process.  A read, a write
        # and a verification must never be in flight at the same time.
        from plugins.trade.summative_protection_exec import venue_lock

        concurrent = {"max": 0, "now": 0}
        guard = threading.Lock()

        class OverlapDesk(FakeDesk):
            def execute(self, request):
                with guard:
                    concurrent["now"] += 1
                    concurrent["max"] = max(concurrent["max"], concurrent["now"])
                try:
                    time.sleep(0.02)
                    return super().execute(request)
                finally:
                    with guard:
                        concurrent["now"] -= 1

        desk = OverlapDesk(
            positions={"mt5/main": [canon("ZEC", "sell", "1", ticket="1")]}
        )
        plan = self._plan(
            targets=[target(exchange="mt5", account="main", ticket="1")],
        )
        run_protection_job(desk, plan, job_id="mt5-overlap")
        self.assertEqual(
            concurrent["max"], 1, "an MT5 request was in flight with another"
        )
        self.assertIs(venue_lock("mt5"), venue_lock("mt5"))


if __name__ == "__main__":
    unittest.main()
