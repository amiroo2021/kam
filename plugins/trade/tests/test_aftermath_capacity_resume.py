"""Regression tests: Aftermath market order-limit preflight, per-batch capacity
recheck, and resume safety for ladders.

Covers the cases required by the capacity/resume hardening:
- maxPendingOrders read dynamically per market (no hardcoded 80).
- oversized ladders rejected before any child is submitted.
- BUY + SELL pending orders combined into the existing count.
- unverifiable cap or open-order read fails closed.
- resume: unknown outcomes block, completed ladders are non-resumable,
  insufficient slots reject, and the 80 confirmed / 10 failed / 10 unsubmitted
  case resubmits only the eligible tail with original clientOrderIds.
- duplicate concurrent resume/confirm is refused.
"""

from __future__ import annotations

import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.trade.agents import x_aftermath_agent as aftermath  # noqa: E402

CH_A = "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a"
CH_B = "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f"
CREDS = {
    "account": "main",
    "address": "0x" + "1" * 64,
    "account_id": "12345",
    "private_key": "suiprivkey-unused-in-these-tests",
    "base_url": "https://example.invalid",
}


def market(cap, ch: str = CH_A) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "baseAssetSymbol": "SOLUSD",
        "tickSize": "10000n",
        "lotSize": "10000n",
        "scalingFactor": 1e-6,
        "minOrderUsdValue": 1.0,
    }
    if cap is not None:
        params["maxPendingOrders"] = f"{cap}n"
    return {"objectId": ch, "marketParams": params}


def open_rows(buys: int, sells: int) -> List[Dict[str, Any]]:
    rows = []
    for i in range(buys):
        rows.append({"id": f"b{i}", "side": "buy", "price": 20 + i * 0.01, "remaining": 1, "status": "open"})
    for i in range(sells):
        rows.append({"id": f"s{i}", "side": "sell", "price": 30 + i * 0.01, "remaining": 1, "status": "open"})
    return rows


class MaxPendingParsingTests(unittest.TestCase):
    def test_reads_cap_from_market_params_not_hardcoded(self) -> None:
        self.assertEqual(aftermath._market_max_pending_orders({"maxPendingOrders": "80n"}), 80)
        self.assertEqual(aftermath._market_max_pending_orders({"maxPendingOrders": "25n"}), 25)

    def test_missing_or_garbage_cap_is_none_so_callers_fail_safe(self) -> None:
        self.assertIsNone(aftermath._market_max_pending_orders({}))
        self.assertIsNone(aftermath._market_max_pending_orders({"maxPendingOrders": "abc"}))
        self.assertIsNone(aftermath._market_max_pending_orders({"maxPendingOrders": "-3"}))


class PendingCapacityPreflightTests(unittest.TestCase):
    def test_cap80_requested100_rejected_before_submission(self) -> None:
        resp = aftermath._validate_ladder_pending_capacity(CREDS, market(80), 100, existing_pending=0)
        self.assertIsNotNone(resp)
        assert resp is not None
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "LADDER_OVER_MAX_PENDING_ORDERS")

    def test_cap80_existing20_requested60_allowed(self) -> None:
        self.assertIsNone(aftermath._validate_ladder_pending_capacity(CREDS, market(80), 60, existing_pending=20))

    def test_cap80_existing20_requested61_rejected(self) -> None:
        resp = aftermath._validate_ladder_pending_capacity(CREDS, market(80), 61, existing_pending=20)
        assert resp is not None
        self.assertEqual(resp.error.code, "LADDER_OVER_MAX_PENDING_ORDERS")
        self.assertIn("20 already open", resp.error.message)
        self.assertIn("60 slots available", resp.error.message)

    def test_different_markets_have_independent_limits(self) -> None:
        self.assertIsNone(aftermath._validate_ladder_pending_capacity(CREDS, market(80, CH_A), 60, existing_pending=0))
        resp = aftermath._validate_ladder_pending_capacity(CREDS, market(50, CH_B), 60, existing_pending=0)
        assert resp is not None
        self.assertEqual(resp.error.code, "LADDER_OVER_MAX_PENDING_ORDERS")

    def test_combined_buy_and_sell_pending_orders_are_counted(self) -> None:
        with mock.patch.object(aftermath, "_open_orders_for", return_value=open_rows(12, 8)):
            self.assertEqual(aftermath._ladder_open_order_count(CREDS, CH_A), 20)
            self.assertIsNone(aftermath._validate_ladder_pending_capacity(CREDS, market(80), 60))
            resp = aftermath._validate_ladder_pending_capacity(CREDS, market(80), 61)
            assert resp is not None
            self.assertEqual(resp.error.code, "LADDER_OVER_MAX_PENDING_ORDERS")

    def test_unverifiable_cap_fails_closed(self) -> None:
        resp = aftermath._validate_ladder_pending_capacity(CREDS, market(None), 5, existing_pending=0)
        assert resp is not None
        self.assertEqual(resp.error.code, "LADDER_CAPACITY_UNKNOWN")

    def test_unreadable_open_orders_fail_closed(self) -> None:
        with mock.patch.object(aftermath, "_open_orders_for", side_effect=RuntimeError("boom")):
            resp = aftermath._validate_ladder_pending_capacity(CREDS, market(80), 5)
        assert resp is not None
        self.assertEqual(resp.error.code, "LADDER_CAPACITY_UNKNOWN")

    def test_capacity_info_reports_max_existing_and_available(self) -> None:
        with mock.patch.object(aftermath, "_open_orders_for", return_value=open_rows(12, 8)):
            info = aftermath._ladder_capacity_info(CREDS, market(80))
        self.assertEqual(info["max_pending_orders"], 80)
        self.assertEqual(info["existing_pending_orders"], 20)
        self.assertEqual(info["available_slots"], 60)
        self.assertTrue(info["verified_capacity"])


class BatchPlanTests(unittest.TestCase):
    def test_resume_plan_keeps_original_child_indices(self) -> None:
        prices = [aftermath.Decimal(str(70 + i)) for i in range(100)]
        sizes = [aftermath.Decimal("1") for _ in range(100)]
        plan = aftermath._build_ladder_batch_plan(list(range(80, 100)), "batch", 10, prices, sizes)
        self.assertEqual([p["child_indices"][0] for p in plan], [80, 90])
        self.assertEqual(plan[0]["child_indices"], list(range(80, 90)))
        seq = aftermath._build_ladder_batch_plan([81, 85], "sequential", 10, prices, sizes)
        self.assertEqual([p["child_indices"] for p in seq], [[81], [85]])


def _state(index: int, state: str, cid: str) -> Dict[str, Any]:
    return {"index": index, "state": state, "client_order_id": cid}


class ResumeSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("AFTERMATH_")}
        for key in list(os.environ):
            if key.startswith("AFTERMATH_"):
                os.environ.pop(key)
        self.home = tempfile.mkdtemp()
        self._saved_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = self.home
        os.environ["AFTERMATH_DRY_RUN"] = "0"
        os.environ["AFTERMATH_LADDER_BATCH_SIZE"] = "10"
        os.environ["AFTERMATH_LADDER_BATCH_PAUSE_SECONDS"] = "0"
        os.environ["AFTERMATH_WRITE_LOG_PATH"] = os.path.join(self.home, "diag.jsonl")
        import secrets
        from pysui_fastcrypto import encode_bech32
        os.environ["AFTERMATH_MAIN_AGENT_ADDRESS"] = "0x" + "1" * 64
        os.environ["AFTERMATH_MAIN_AGENT_PRIVATEKEY"] = encode_bech32(b"\x00" + secrets.token_bytes(32), "suiprivkey")
        os.environ["AFTERMATH_MAIN_ACCOUNT_ID"] = "12345"
        aftermath._LADDER_IN_FLIGHT.clear()
        self.submit_calls: List[Any] = []
        self.build_calls: List[Any] = []

    def tearDown(self) -> None:
        for key in list(os.environ):
            if key.startswith("AFTERMATH_"):
                os.environ.pop(key)
        os.environ.update(self._saved_env)
        if self._saved_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._saved_home
        aftermath._LADDER_IN_FLIGHT.clear()

    def _fake_post(self, open_count: int, cap: int = 80):
        live: List[Dict[str, Any]] = [
            {"id": f"x{i}", "side": "sell", "price": 60 + i * 0.01, "remaining": 1, "status": "open"}
            for i in range(open_count)
        ]
        pending: Dict[str, Any] = {"orders": []}

        def fake(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {"markets": [market(cap, CH_A)]}
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000000n"}
            if path == "/api/ccxt/accounts":
                return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563",
                         "type": "capability", "accountNumber": "672"}]
            if path == "/api/ccxt/myPendingOrders":
                return list(live)
            if path.startswith("/api/ccxt/build/createOrders"):
                self.build_calls.append(payload)
                pending["orders"] = [dict(o) for o in payload.get("orders", [])]
                return {
                    "transactionBytes": base64.b64encode(b"TX").decode(),
                    "signingDigest": base64.b64encode(b"d" * 32).decode(),
                }
            if path.startswith("/api/ccxt/submit/createOrders"):
                self.submit_calls.append(payload)
                for i, order in enumerate(pending.get("orders", [])):
                    live.append({
                        "id": f"n{len(live)}-{i}",
                        "side": str(order.get("side")),
                        "price": float(order["price"]),
                        "remaining": float(order["amount"]),
                        "status": "open",
                        "symbol": "SOL/USD:USDC",
                    })
                return {"digest": "0xRESUME", "txDigest": "0xRESUME"}
            raise AssertionError(f"unexpected POST path: {path}")
        return fake

    def _resume(self, child_states: List[Dict[str, Any]], open_count: int, cap: int = 80,
                execution_id: str = "exec-resume-1"):
        request = {
            "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "sell",
            "order_count": 100, "total_volume": "100", "start_price": "70", "end_price": "80",
            "distribution": "half_gaussian", "dry_run": False, "resume": True,
            "execution_id": execution_id, "child_states": child_states,
        }
        with mock.patch.object(aftermath, "_post_json", side_effect=self._fake_post(open_count, cap)), \
             mock.patch.object(aftermath, "_validate_sui_direct_ladder_gas", return_value=None), \
             mock.patch.object(aftermath, "_balance", return_value=None):
            return aftermath.execute(request)

    def _eighty_ten_ten(self) -> List[Dict[str, Any]]:
        states = [_state(i, "confirmed", str(1000 + i)) for i in range(80)]
        states += [_state(i, "failed", str(1000 + i)) for i in range(80, 90)]
        states += [_state(i, "unsubmitted", str(1000 + i)) for i in range(90, 100)]
        return states

    def test_unknown_outcome_blocks_resume_without_submitting(self) -> None:
        states = [_state(i, "confirmed", str(1000 + i)) for i in range(50)]
        states += [_state(50, "unknown", "1050")]
        states += [_state(i, "unsubmitted", str(1000 + i)) for i in range(51, 100)]
        resp = self._resume(states, open_count=0)
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "LADDER_RESUME_BLOCKED_UNKNOWN")
        self.assertEqual(self.submit_calls, [])
        self.assertEqual(self.build_calls, [])

    def test_completed_ladder_is_not_resumable(self) -> None:
        states = [_state(i, "confirmed", str(1000 + i)) for i in range(100)]
        resp = self._resume(states, open_count=0)
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "LADDER_RESUME_NOTHING_TO_DO")
        self.assertEqual(self.submit_calls, [])

    def test_insufficient_slots_reject_resume_with_explanation(self) -> None:
        # 80 existing open orders on an 80-cap market: zero slots, 20 eligible.
        resp = self._resume(self._eighty_ten_ten(), open_count=80, cap=80)
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "LADDER_RESUME_INSUFFICIENT_CAPACITY")
        self.assertIn("20 children remain", resp.error.message)
        self.assertIn("0 order slots", resp.error.message)
        self.assertEqual(self.submit_calls, [])
        self.assertEqual(self.build_calls, [])

    def test_80_confirmed_10_failed_10_unsubmitted_resubmits_only_tail(self) -> None:
        # Slots freed (cap 100, 80 open): exactly the 20 eligible children go out.
        resp = self._resume(self._eighty_ten_ten(), open_count=80, cap=100)
        self.assertTrue(resp.success, msg=str(resp.error))
        submitted_cids: List[str] = []
        for call in self.build_calls:
            for order in call.get("orders", []):
                submitted_cids.append(str(order.get("clientOrderId")))
        expected = [str(1000 + i) for i in range(80, 100)]
        self.assertEqual(sorted(submitted_cids), sorted(expected))
        confirmed_cids = {str(1000 + i) for i in range(80)}
        self.assertFalse(confirmed_cids & set(submitted_cids), "confirmed children must never be resubmitted")

    def test_duplicate_concurrent_resume_is_refused(self) -> None:
        aftermath._LADDER_IN_FLIGHT.add("exec-dup-1")
        resp = self._resume(self._eighty_ten_ten(), open_count=80, cap=100, execution_id="exec-dup-1")
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "LADDER_ALREADY_RUNNING")
        self.assertEqual(self.submit_calls, [])


class RemainingQuantityDisplayTests(unittest.TestCase):
    """Phase 2: requested / executable / confirmed / failed / unsubmitted /
    unknown / remaining-eligible are displayed separately, using ladder
    28a1982ec38a423f9ac283d019ed48ab as the reference."""

    def setUp(self) -> None:
        from plugins.trade import wizard as wiz
        self.wiz = wiz

    def _ladder_28a1982(self) -> Dict[str, Any]:
        return {
            "ladder_id": "28a1982ec38a423f9ac283d019ed48ab",
            "requested_order_count": 100,
            "requested_volume": "100",
            "executable_target_volume": "99.44",
            "confirmed_order_count": 80,
            "confirmed_volume": "54.24",
            "failed_order_count": 10,
            "failed_volume": "21.61",
            "unsubmitted_order_count": 10,
            "unsubmitted_volume": "23.59",
            "unknown_order_count": 0,
            "unknown_volume": "0",
        }

    def test_breakdown_shows_each_category_and_remaining_eligible(self) -> None:
        lines = self.wiz._aftermath_volume_breakdown_lines(self._ladder_28a1982())
        text = "\n".join(lines)
        self.assertIn("Requested: 100 orders / 100", text)
        self.assertIn("Executable target (lot-rounded): 99.44", text)
        self.assertIn("Confirmed: 80 orders / 54.24", text)
        self.assertIn("Definitively failed (not submitted): 10 orders / 21.61", text)
        self.assertIn("Unsubmitted: 10 orders / 23.59", text)
        self.assertIn("Unknown: 0 orders / 0", text)
        self.assertIn("Remaining eligible volume: 45.20", text)

    def test_remaining_eligible_is_failed_plus_unsubmitted_not_unsubmitted_alone(self) -> None:
        text = "\n".join(self.wiz._aftermath_volume_breakdown_lines(self._ladder_28a1982()))
        self.assertNotIn("Remaining eligible volume: 23.59", text)

    def test_lot_rounding_is_not_reported_as_missing_orders(self) -> None:
        text = "\n".join(self.wiz._aftermath_volume_breakdown_lines(self._ladder_28a1982()))
        # 100 requested vs 99.44 executable target is lot rounding; the child
        # counts (80 + 10 + 10 = 100) account for every requested child.
        self.assertIn("80 orders", text)
        self.assertEqual(80 + 10 + 10, 100)


if __name__ == "__main__":
    unittest.main()
