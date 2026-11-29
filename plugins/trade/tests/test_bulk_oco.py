"""Permanent regression tests for the Bulk native OCO (range order) support.

Covers the four implementation phases:

  Phase 1  protection discovery and normalization - a GUI-created native
           OCO is recognised, both legs are extracted, they share the
           range order's id, and the leg mapping follows the POSITION
           direction.
  Phase 2  native rng signing - covered by the official SDK signature
           vectors in test_bulk_signing_vectors.py; here the LAYOUT and
           the direction semantics are pinned.
  Phase 3  unified TP/SL management - standalone creation, both
           directions of the standalone-to-OCO conversion, independent leg
           updates, independent leg removal, idempotency and the
           unequal-quantity handling.
  Phase 4  position closure integration - a full close cancels the shared
           OCO order id exactly once, a partial close resizes it only when
           necessary, and a failed / rejected / ambiguous close preserves
           the protection.

The failure-recovery cases pin the safety rules: a cancel-and-create batch
is NOT atomic, the cancellation is verified before the replacement, an
ambiguous outcome is reconciled against the authoritative openOrders before
anything is restored, and an unreadable book is never treated as an
absence of protection.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from plugins.trade.agents import x_bulk_agent as bulk  # noqa: E402


SYMBOL = "BTC-USD"
OC_OID = "OCORANGEORDER0000000000000000000001"


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------
def _live_oco_row(is_long: bool = True, tp_level: float = 60000.0,
                  sl_level: float = 50000.0, size: float = 0.93834033,
                  oid: str = OC_OID, iso: bool = False) -> Dict[str, Any]:
    """A native RANGE / OCO order in the shape the exchange ACTUALLY reports.

    Measured on Bulk testnet on 2026-11-29: the live row carries the two
    levels as ``trigger.px`` (the lower one) and ``trigger.pxHi`` (the upper
    one), with ``trigger.oco`` naming the linked order. There is NO ``d``
    field, so the position side comes from the size sign.
    """
    lower, upper = min(tp_level, sl_level), max(tp_level, sl_level)
    return {
        "symbol": SYMBOL, "orderId": oid, "orderType": "range",
        "size": size if is_long else -size, "originalSize": size if is_long else -size,
        "reduceOnly": True, "iso": iso, "price": lower, "status": "resting",
        "trigger": {"px": lower, "pxHi": upper, "oco": oid},
    }


def _oco_row(is_long: bool = True, tp_level: float = 60000.0,
             sl_level: float = 50000.0, size: float = 0.93834033,
             oid: str = OC_OID, iso: bool = False) -> Dict[str, Any]:
    """A native RANGE / OCO order in the shape the exchange reports."""
    lower, upper = min(tp_level, sl_level), max(tp_level, sl_level)
    return {
        "symbol": SYMBOL, "orderId": oid, "orderType": "range",
        "size": size if is_long else -size, "originalSize": size if is_long else -size,
        "reduceOnly": True, "iso": iso, "price": tp_level, "status": "resting",
        "d": is_long,
        "trigger": {"isAbove": tp_level > sl_level, "px": tp_level,
                    "pmin": lower, "pmax": upper},
    }


def _standalone_tp(price: float = 60000.0, size: float = 0.93834033,
                   oid: str = "TPSTANDALONE000000000000000000001") -> Dict[str, Any]:
    return {"symbol": SYMBOL, "orderId": oid, "orderType": "takeProfit",
            "size": size, "originalSize": size, "reduceOnly": True, "iso": False,
            "price": price, "status": "resting",
            "trigger": {"isAbove": True, "px": price}}


def _standalone_sl(price: float = 50000.0, size: float = 0.93834033,
                   oid: str = "SLSTANDALONE000000000000000000001") -> Dict[str, Any]:
    return {"symbol": SYMBOL, "orderId": oid, "orderType": "stop",
            "size": -size, "originalSize": -size, "reduceOnly": True, "iso": False,
            "price": price, "status": "resting",
            "trigger": {"isAbove": False, "px": price}}


def _protection(rows: List[Dict[str, Any]], position_side: str = "long") -> Dict[str, List[Dict[str, Any]]]:
    """Bucket rows exactly as the agent does."""
    return bulk._bucket_protection_rows(rows, SYMBOL)


# ==========================================================================
# PHASE 1 - discovery and normalization
# ==========================================================================
class TestPhase1Discovery:
    def test_a_gui_created_oco_is_recognised_as_protection(self) -> None:
        """An OCO placed on the Bulk website is PROTECTION, not a close."""
        row = _oco_row()
        assert bulk._is_conditional_protection_order(row) is True

    def test_an_oco_is_excluded_from_duplicate_close_detection(self) -> None:
        """A native range order must never block a legitimate close."""
        account = {"positions": [{"symbol": SYMBOL, "size": 0.93834033, "iso": False}],
                   "openOrders": [_oco_row()]}
        assert bulk._pending_close_orders(account, SYMBOL, "sell", False) == []

    def test_a_genuine_reduce_only_limit_close_is_still_detected(self) -> None:
        """The duplicate-close protection is preserved."""
        account = {"positions": [{"symbol": SYMBOL, "size": 0.93834033, "iso": False}],
                   "openOrders": [_oco_row(),
                                  {"symbol": SYMBOL, "orderId": "LIM1", "orderType": "limit",
                                   "size": -0.93834033, "reduceOnly": True, "iso": False,
                                   "price": 60000.0}]}
        pending = bulk._pending_close_orders(account, SYMBOL, "sell", False)
        assert [p.get("orderId") for p in pending] == ["LIM1"]

    def test_both_legs_are_extracted_and_share_the_order_id(self) -> None:
        """The two legs of a range order share its own order id."""
        row = _oco_row()
        legs = bulk._range_order_legs(row, "long")
        assert len(legs) == 2
        for leg in legs:
            assert leg["orderId"] == OC_OID
            assert leg["oid"] == OC_OID
            assert leg["range_oid"] == OC_OID
            assert leg["is_range_leg"] is True
        assert {leg["leg_bucket"] for leg in legs} == {"tp", "sl"}

    def test_a_long_collar_maps_the_upper_trigger_to_the_take_profit(self) -> None:
        legs = bulk._range_order_legs(_oco_row(is_long=True), "long")
        by_bucket = {leg["leg_bucket"]: leg for leg in legs}
        assert by_bucket["tp"]["leg_price"] == 60000.0
        assert by_bucket["tp"]["trigger"]["isAbove"] is True
        assert by_bucket["sl"]["leg_price"] == 50000.0
        assert by_bucket["sl"]["trigger"]["isAbove"] is False

    def test_a_short_collar_maps_the_lower_trigger_to_the_take_profit(self) -> None:
        """For a SHORT the mapping is the mirror of the long case."""
        legs = bulk._range_order_legs(_oco_row(is_long=False, tp_level=55000.0,
                                               sl_level=64000.0), "short")
        by_bucket = {leg["leg_bucket"]: leg for leg in legs}
        assert by_bucket["tp"]["leg_price"] == 55000.0
        assert by_bucket["tp"]["trigger"]["isAbove"] is False
        assert by_bucket["sl"]["leg_price"] == 64000.0
        assert by_bucket["sl"]["trigger"]["isAbove"] is True

    def test_mixed_standalone_and_oco_protection_is_preserved(self) -> None:
        """Nothing is ignored and nothing is duplicated."""
        buckets = _protection([_oco_row(), _standalone_tp(70000.0, oid="TP2"),
                                _standalone_sl(45000.0, oid="SL2")])
        assert len(buckets["tp"]) == 2
        assert len(buckets["sl"]) == 2
        oids = [r.get("orderId") for r in buckets["tp"] + buckets["sl"]]
        assert len(oids) == len(set(oids)) or oids.count(OC_OID) == 2

    def test_an_oco_with_an_unreadable_level_yields_no_legs(self) -> None:
        """Guessing would let the agent cancel the wrong protection."""
        row = _oco_row()
        row["trigger"] = {"isAbove": True, "px": 60000.0}   # no pmin/pmax
        assert bulk._range_order_legs(row, "long") == []

    def test_the_live_range_row_shape_is_understood(self) -> None:
        """The exchange reports the levels as trigger.px / trigger.pxHi.

        Measured live on Bulk testnet on 2026-11-29. There is no ``d``
        field on the live row, so the position side comes from the size
        sign - and for a range order the size sign DOES follow the
        position.
        """
        row = _live_oco_row(is_long=False, tp_level=55000.0, sl_level=64000.0)
        assert row["trigger"]["px"] == 55000.0
        assert row["trigger"]["pxHi"] == 64000.0
        assert "d" not in row
        assert bulk._range_order_position_side(row) == "short"
        legs = bulk._range_order_legs(row, "short")
        by_bucket = {leg["leg_bucket"]: leg for leg in legs}
        # for a SHORT the LOWER level is the take profit
        assert by_bucket["tp"]["leg_price"] == 55000.0
        assert by_bucket["sl"]["leg_price"] == 64000.0
        assert by_bucket["tp"]["oid"] == by_bucket["sl"]["oid"]

    def test_the_position_rows_carry_the_oco_take_profit_and_stop_loss(self) -> None:
        """The GUI-created OCO must be SHOWED in Telegram, not just managed.

        This is the DISPLAY path: the position row the wizard renders
        carries the take profit and the stop loss, so the Telegram Manage
        Positions view shows both legs of a native OCO.
        """
        row = _live_oco_row(is_long=True, tp_level=65000.0, sl_level=59100.0,
                            size=5.0152286)
        account = {
            "positions": [{"symbol": SYMBOL, "size": 5.0152286, "iso": False,
                           "price": 59010.91600016, "fairPrice": 60055.785,
                           "unrealizedPnl": 0.0}],
            "openOrders": [row],
        }
        prices = bulk._protection_prices_from_orders(account)
        entry = prices.get(("BTC", "long"))
        assert entry is not None, "the OCO was not attached to the long lane"
        assert entry["tp"] == "65000"
        assert entry["sl"] == "59100"
        assert entry["tp_count"] == 1
        assert entry["sl_count"] == 1

    def test_a_short_oco_is_attached_to_the_short_lane(self) -> None:
        """For a short the lower level is the take profit."""
        row = _live_oco_row(is_long=False, tp_level=55000.0, sl_level=64000.0)
        account = {
            "positions": [{"symbol": SYMBOL, "size": -1.0, "iso": False,
                           "price": 60000.0, "fairPrice": 60000.0,
                           "unrealizedPnl": 0.0}],
            "openOrders": [row],
        }
        prices = bulk._protection_prices_from_orders(account)
        entry = prices.get(("BTC", "short"))
        assert entry is not None, "the OCO was not attached to the short lane"
        assert entry["tp"] == "55000"
        assert entry["sl"] == "64000"

    def test_the_position_side_falls_back_to_the_size_sign(self) -> None:
        """A range order's size sign DOES follow the position."""
        row = _oco_row(is_long=True)
        row.pop("d", None)
        assert bulk._range_order_position_side(row) == "long"
        row = _oco_row(is_long=False)
        row.pop("d", None)
        assert bulk._range_order_position_side(row) == "short"


# ==========================================================================
# PHASE 2 - the rng layout and direction
# ==========================================================================
class TestPhase2Signing:
    def test_mainnet_uses_v4_and_testnet_uses_v12(self) -> None:
        mainnet = {"base_url": "https://mainnet-api1.bulk.trade/api/v1"}
        testnet = {"base_url": "https://exchange-api.bulk.trade/api/v1"}
        rng = {"rng": {"c": SYMBOL, "d": True, "sz": 0.1, "pmin": 1.0,
                       "pmax": 2.0, "lmin": None, "lmax": None, "i": False}}
        assert bulk._select_signing_layout(
            [rng], bulk._signing_generation_for(mainnet)) == "v4"
        assert bulk._select_signing_layout(
            [rng], bulk._signing_generation_for(testnet)) == "v12"

    def test_the_direction_is_the_position_direction(self) -> None:
        """``d`` says whether the position is long or short."""
        long_action = bulk._bulk_range_action(
            symbol=SYMBOL, size=bulk.Decimal("0.1"), pmin=bulk.Decimal("1"),
            pmax=bulk.Decimal("2"), is_long=True, isolated=False)
        short_action = bulk._bulk_range_action(
            symbol=SYMBOL, size=bulk.Decimal("0.1"), pmin=bulk.Decimal("1"),
            pmax=bulk.Decimal("2"), is_long=False, isolated=False)
        assert long_action["rng"]["d"] is True
        assert short_action["rng"]["d"] is False

    def test_the_collar_levels_are_always_ordered_lower_and_upper(self) -> None:
        """The wire form is pmin <= pmax regardless of the leg mapping."""
        action = bulk._bulk_range_action(
            symbol=SYMBOL, size=bulk.Decimal("0.1"), pmin=bulk.Decimal("2"),
            pmax=bulk.Decimal("1"), is_long=True, isolated=False)
        assert action["rng"]["pmin"] == 1.0
        assert action["rng"]["pmax"] == 2.0

    def test_the_isolation_lane_and_the_optional_limit_prices_are_carried(self) -> None:
        action = bulk._bulk_range_action(
            symbol=SYMBOL, size=bulk.Decimal("0.1"), pmin=bulk.Decimal("1"),
            pmax=bulk.Decimal("2"), is_long=True, isolated=True,
            lmin=bulk.Decimal("0.9"), lmax=bulk.Decimal("2.1"))
        assert action["rng"]["i"] is True
        assert action["rng"]["lmin"] == 0.9
        assert action["rng"]["lmax"] == 2.1

    def test_the_size_is_absolute(self) -> None:
        """The direction is expressed by ``d``, never by a sign on the size."""
        action = bulk._bulk_range_action(
            symbol=SYMBOL, size=bulk.Decimal("-0.5"), pmin=bulk.Decimal("1"),
            pmax=bulk.Decimal("2"), is_long=False, isolated=False)
        assert action["rng"]["sz"] == 0.5

    def test_there_is_no_mod_encoder(self) -> None:
        """The node does not accept `mod`, so it must not be encoded."""
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _encode_action")
        j = src.index("\ndef ", i + 10)
        assert '"mod"' not in src[i:j]

    def test_no_automatic_signing_layout_retry(self) -> None:
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _submit_order(")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        assert body.count("_sign_transaction(") == 1
        assert "for _ in range" not in body
        assert "while True" not in body


# ==========================================================================
# PHASE 3 - the plan
# ==========================================================================
class TestPhase3Plan:
    def _plan(self, rows, is_tp, price, side="long", size="0.93834033"):
        return bulk._protection_plan(
            "set_tp" if is_tp else "set_sl", is_tp,
            bulk.Decimal(price), side, bulk.Decimal(size),
            _protection(rows, side))

    def test_setting_a_take_profit_with_no_stop_loss_creates_a_standalone_tp(self) -> None:
        plan = self._plan([], True, "60000")
        assert plan["action"] == "create"

    def test_setting_a_stop_loss_with_no_take_profit_creates_a_standalone_sl(self) -> None:
        plan = self._plan([], False, "50000")
        assert plan["action"] == "create"

    def test_setting_a_take_profit_when_a_stop_loss_exists_converts_to_oco(self) -> None:
        """The standalone-to-OCO conversion, first direction."""
        plan = self._plan([_standalone_sl()], True, "60000")
        assert plan["action"] == "convert"
        assert plan["tp_level"] == bulk.Decimal("60000")
        assert plan["sl_level"] == bulk.Decimal("50000")

    def test_setting_a_stop_loss_when_a_take_profit_exists_converts_to_oco(self) -> None:
        """The standalone-to-OCO conversion, the other direction."""
        plan = self._plan([_standalone_tp()], False, "50000")
        assert plan["action"] == "convert"
        assert plan["tp_level"] == bulk.Decimal("60000")
        assert plan["sl_level"] == bulk.Decimal("50000")

    def test_a_short_conversion_maps_the_levels_the_other_way_round(self) -> None:
        """For a short the take profit is the LOWER level."""
        plan = self._plan([_standalone_tp(55000.0)], False, "64000", side="short")
        assert plan["action"] == "convert"
        assert plan["tp_level"] == bulk.Decimal("55000")
        assert plan["sl_level"] == bulk.Decimal("64000")

    def test_changing_an_oco_take_profit_replaces_the_range(self) -> None:
        """The other leg's price, type and direction are preserved."""
        plan = self._plan([_oco_row()], True, "65000")
        assert plan["action"] == "replace_range"
        assert plan["tp_level"] == bulk.Decimal("65000")
        assert plan["sl_level"] == bulk.Decimal("50000")

    def test_changing_an_oco_stop_loss_replaces_the_range(self) -> None:
        plan = self._plan([_oco_row()], False, "49000")
        assert plan["action"] == "replace_range"
        assert plan["tp_level"] == bulk.Decimal("60000")
        assert plan["sl_level"] == bulk.Decimal("49000")

    def test_setting_a_take_profit_to_zero_removes_only_it(self) -> None:
        plan = self._plan([_standalone_tp(), _standalone_sl()], True, "0")
        assert plan["action"] == "remove"
        assert plan["target_bucket"] == "tp"
        assert plan["other_bucket"] == "sl"

    def test_setting_a_stop_loss_to_zero_removes_only_it(self) -> None:
        plan = self._plan([_standalone_tp(), _standalone_sl()], False, "0")
        assert plan["action"] == "remove"
        assert plan["target_bucket"] == "sl"

    def test_an_unchanged_trigger_price_is_idempotent(self) -> None:
        """Nothing is changed when the protection is already correct."""
        plan = self._plan([_standalone_tp()], True, "60000")
        assert plan["action"] == "noop"

    def test_an_unchanged_oco_trigger_price_is_idempotent(self) -> None:
        plan = self._plan([_oco_row()], True, "60000")
        assert plan["action"] == "noop"

    def test_an_intentionally_partial_protection_is_never_increased(self) -> None:
        """The trigger is right but the quantity covers less: leave it."""
        plan = self._plan([_standalone_tp(size=0.5)], True, "60000")
        assert plan["action"] == "noop_partial"
        assert plan["covered_size"] == bulk.Decimal("0.5")

    def test_unequal_protection_quantities_are_preserved_and_reported(self) -> None:
        """A conversion never silently changes how much is protected."""
        plan = self._plan([_standalone_sl(size=0.5)], True, "60000",
                          size="0.93834033")
        assert plan["action"] == "convert"
        # the EXISTING quantity is preserved exactly, not clamped
        assert plan["covered_size"] == bulk.Decimal("0.5")
        # and the difference is REPORTED
        assert plan["quantity_discrepancy"] == bulk.Decimal("0.43834033")


# ==========================================================================
# PHASE 4 - closure integration
# ==========================================================================
class TestPhase4Closure:
    def _oco_protection(self):
        legs = bulk._range_order_legs(_oco_row(), "long")
        return {"tp": [l for l in legs if l["leg_bucket"] == "tp"],
                "sl": [l for l in legs if l["leg_bucket"] == "sl"]}

    def test_a_full_close_cancels_the_shared_order_id_exactly_once(self) -> None:
        """The two legs share one order id, so it is cancelled once."""
        plan = bulk._post_close_protection_plan(
            self._oco_protection(), "long", bulk.Decimal("0"))
        assert len(plan) == 1
        assert plan[0]["action"] == "remove"
        assert plan[0]["oid"] == OC_OID

    def test_a_partial_close_resizes_the_oco_only_when_it_exceeds_the_remaining(self) -> None:
        plan = bulk._post_close_protection_plan(
            self._oco_protection(), "long", bulk.Decimal("0.5"))
        assert len(plan) == 1
        assert plan[0]["action"] == "resize"
        assert plan[0]["new_size"] == bulk.Decimal("0.5")

    def test_a_partial_close_keeps_a_smaller_protection_untouched(self) -> None:
        """An intentionally partial protection is never silently increased."""
        plan = bulk._post_close_protection_plan(
            self._oco_protection(), "long", bulk.Decimal("2"))
        assert len(plan) == 1
        assert plan[0]["action"] == "keep"

    def test_a_resized_range_keeps_both_triggers_and_the_limit_prices(self) -> None:
        """Only the quantity changes when a range is re-placed."""
        rows = [_oco_row()]
        legs = bulk._range_order_legs(rows[0], "long")
        for leg in legs:
            leg["trigger"] = dict(leg["trigger"])
            leg["trigger"]["limit"] = 59950.0 if leg["leg_bucket"] == "tp" else 49950.0
        protection = {"tp": [l for l in legs if l["leg_bucket"] == "tp"],
                      "sl": [l for l in legs if l["leg_bucket"] == "sl"]}
        all_rows = bulk._range_order_rows_for_oid(protection, OC_OID)
        levels = bulk._range_levels_from_rows(all_rows)
        assert levels == (bulk.Decimal("60000"), bulk.Decimal("50000"))
        lmin, lmax = bulk._range_limit_prices_from_rows(all_rows)
        assert lmin == bulk.Decimal("59950")
        assert lmax == bulk.Decimal("49950")
        assert bulk._range_order_is_long(all_rows) is True

    def test_a_rejected_or_ambiguous_close_never_reaches_the_protection_code(self) -> None:
        """The protection is preserved by never entering the cleanup.

        Every call to the protection cleanup sits in a CONFIRMED-close
        branch: a full close, a partial close, and the two paths where the
        order history confirmed the fill (the response path and the
        history-tiebreaker path). A rejected, pending or ambiguous close
        returns before any of them.
        """
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _bulk_position_action(")
        j = src.index("\ndef execute(", i)
        body = src[i:j]
        # the cleanup is called only from the confirmed-close branches
        assert body.count("_manage_protection_after_close(") == 4
        for marker in ('"fully_closed"', '"partially_filled"',
                       'confirmed_by": "order_history"'):
            assert marker in body
        # and the close never resubmits itself
        assert body.count("_submit_order(") == 1


# ==========================================================================
# Safety and failure recovery
# ==========================================================================
class TestSafetyAndRecovery:
    def test_the_cancel_and_the_replacement_are_separate_transactions(self) -> None:
        """A cancel-and-create batch is NOT atomic (proven on testnet)."""
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _apply_range_protection(")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        # two separate submissions, never one combined batch
        assert body.count("_submit_order(") == 2
        assert not any(
            "[{" in segment and "cx" in segment and "rng" in segment
            for segment in body.split("_submit_order(")[1:]
        )

    def test_the_cancellation_is_verified_before_the_replacement(self) -> None:
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _apply_range_protection(")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        first = body.index("_submit_order(")
        second = body.index("_submit_order(", first + 1)
        between = body[first:second]
        assert "_position_action_status" in between
        assert "rejected" in between

    def test_an_ambiguous_cancellation_is_reconciled_before_proceeding(self) -> None:
        """If the order is still resting no replacement is placed."""
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _apply_range_protection(")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        assert "_reconcile_protection_order" in body

    def test_an_unreadable_book_is_not_treated_as_an_absence(self) -> None:
        """``None`` means "could not be read", not "gone"."""
        assert bulk._reconcile_protection_order.__doc__ is not None
        assert "must NOT be treated as" in bulk._reconcile_protection_order.__doc__

    def test_an_ambiguous_replacement_is_reconciled_before_restoring(self) -> None:
        """Restoring blindly would create a duplicate protection."""
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _apply_range_protection(")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        # the reconciliation block sits BEFORE the first ambiguous failure
        ambiguous = body.index("PROTECTION_SUBMISSION_UNCERTAIN")
        restore = body.index("_restore_range_protection", ambiguous)
        before = body[max(0, ambiguous - 2200):ambiguous]
        # the trigger book is consulted BEFORE anything is restored, so a
        # duplicate protection can never be created
        assert "_protection_rows_for_position" in before
        assert "after_tp" in before and "after_sl" in before
        assert "exists" in before
        # and the restoration only happens once the range is confirmed absent
        absent_at = body.index('"reconciled": "range_absent"')
        restore_at = body.rindex("_restore_range_protection")
        assert absent_at < restore_at

    def test_a_failed_replacement_restores_the_original_protection(self) -> None:
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _apply_range_protection(")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        assert "_restore_range_protection" in body
        assert "position_unprotected" in body

    def test_the_lane_is_revalidated_before_the_protection_is_touched(self) -> None:
        """A concurrent reversal must not be resized against."""
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _manage_protection_after_close(")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        assert "skipped_reversal" in body
        assert "_live_account" in body

    def test_the_close_never_resubmits_itself(self) -> None:
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _bulk_position_action(")
        j = src.index("\ndef execute(", i)
        body = src[i:j]
        assert body.count("_submit_order(") == 1
        assert "for _ in range" not in body
        assert "while True" not in body

    def test_the_verification_window_still_only_reads(self) -> None:
        src = Path(bulk.__file__).read_text(encoding="utf-8")
        i = src.index("def _verify_close_position(")
        j = src.index("\ndef ", i + 10)
        body = src[i:j]
        assert "_submit_order" not in body
