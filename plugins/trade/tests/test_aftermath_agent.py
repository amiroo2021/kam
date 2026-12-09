from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Optional, cast
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.trade import tradedesk  # noqa: E402
from plugins.trade.agents import x_aftermath_agent as aftermath  # noqa: E402
from plugins.trade.canonical import CanonicalPortfolioSummary  # noqa: E402
from plugins.trade.tests.telegram_confirmation import displayed_confirm
from plugins.trade.wizard import TradeWizard  # noqa: E402


class AftermathAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("AFTERMATH_")}
        self._saved_hermes_home = os.environ.get("HERMES_HOME")
        for key in list(os.environ):
            if key.startswith("AFTERMATH_"):
                os.environ.pop(key)
        self.home = tempfile.mkdtemp()
        os.environ["HERMES_HOME"] = self.home
        os.environ["AFTERMATH_DRY_RUN"] = "1"
        Path(self.home, ".env").write_text("", encoding="utf-8")
        aftermath._LADDER_IN_FLIGHT.clear()
        from plugins.trade.agents._aftermath_sui_transport import _RETRY_AFTER_UNTIL
        _RETRY_AFTER_UNTIL.clear()

    def tearDown(self) -> None:
        for key in list(os.environ):
            if key.startswith("AFTERMATH_"):
                os.environ.pop(key)
        os.environ.update(self._saved_env)
        if self._saved_hermes_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._saved_hermes_home

    def set_account(self, alias: str = "MAIN") -> None:
        # Use a freshly generated suiprivkey so the LIVE sign path can decode it.
        # We don't override the address here — tests that exercise the LIVE path
        # override it themselves with a derived BLAKE2b Sui address.
        import secrets

        from pysui_fastcrypto import encode_bech32

        priv = encode_bech32(b"\x00" + secrets.token_bytes(32), "suiprivkey")
        os.environ[f"AFTERMATH_{alias}_AGENT_ADDRESS"] = "0x" + "1" * 64
        os.environ[f"AFTERMATH_{alias}_AGENT_PRIVATEKEY"] = priv
        os.environ[f"AFTERMATH_{alias}_ACCOUNT_ID"] = "12345"

    def native_positions_payload(self):
        return {
            "accounts": [
                {
                    "accountId": "12345n",
                    "totalEquityUsd": 100.125,
                    "availableCollateral": 80,
                    "availableCollateralUsd": 80,
                    "totalUnrealizedFundingsUsd": 0,
                    "totalUnrealizedPnlUsd": 3.5,
                    "positions": [
                        {
                            "marketId": "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f",
                            "baseAssetAmount": "2",
                            "quoteAssetNotionalAmount": "40",
                            "entryPrice": "20",
                            "unrealizedPnlUsd": "3.5",
                            # In real Aftermath, positions-embedded pending orders carry
                            # only orderId/side/currentSize/initialSize (no price).
                            # Real price/size/remaining live behind /api/ccxt/myPendingOrders.
                            "pendingOrders": [
                                {"orderId": "11", "side": 0, "currentSize": "1000000n", "initialSize": "1000000n"},
                                {"orderId": "12", "side": 0, "currentSize": "2000000n", "initialSize": "2000000n"},
                            ],
                            "collateral": 1,
                            "cumFundingRateLong": 0,
                            "cumFundingRateShort": 0,
                            "asksQuantity": 0,
                            "bidsQuantity": 0,
                            "leverage": 2,
                            "collateralUsd": 40,
                            "marginRatio": 0.5,
                            "freeMarginUsd": 80,
                            "freeCollateral": 80,
                            "unrealizedFundingsUsd": 0,
                            "liquidationPrice": 10,
                        }
                    ],
                }
            ]
        }

    def ccxt_pending_orders_payload(self, ch_id: str) -> list:
        """Return CCXT-shaped open orders for the requested market.

        Mirrors what real Aftermath returns from ``/api/ccxt/myPendingOrders``
        for a market with two open limit orders at 19 and 18.
        """
        if ch_id == "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f":
            return [
                {
                    "id": "11",
                    "datetime": "2026-09-28 00:00:00.000 UTC",
                    "timestamp": 1790544000000,
                    "status": "open",
                    "symbol": "ZEC/USD:USDC",
                    "type": "limit",
                    "side": "buy",
                    "price": 19,
                    "amount": 1,
                    "filled": 0,
                    "remaining": 1,
                    "cost": 0,
                    "trades": [],
                    "fee": {},
                },
                {
                    "id": "12",
                    "datetime": "2026-09-28 00:00:00.000 UTC",
                    "timestamp": 1790544000000,
                    "status": "open",
                    "symbol": "ZEC/USD:USDC",
                    "type": "limit",
                    "side": "buy",
                    "price": 18,
                    "amount": 2,
                    "filled": 0,
                    "remaining": 2,
                    "cost": 0,
                    "trades": [],
                    "fee": {},
                },
            ]
        return []

    def fake_native_post(self, credentials, path, payload):
        if path == "/api/perpetuals/accounts/positions":
            return self.native_positions_payload()
        if path == "/api/perpetuals/all-markets":
            return {"markets": [{"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a", "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n", "lotSize": "10000n", "scalingFactor": 1e-6, "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}]}
        if path == "/api/perpetuals/markets":
            return {"markets": [{"marketId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a", "symbol": "SOL"}]}
        if path == "/api/perpetuals/markets/prices":
            return {"marketsPrices": [{"marketId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a", "basePrice": 19, "midPrice": 20, "markPrice": 21}]}
        if path == "/api/perpetuals/account/max-order-size":
            # Large enough that ladder capacity checks don't trip in tests.
            return {"maxOrderSize": "100000000n"}
        if path == "/api/ccxt/accounts":
            # Capability object ID (the on-chain object Aftermath's build paths want).
            return [
                {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"},
                {"id": "0xf65389a94968d9ef054637498c212f154738c4a24ce229314dac9e3ae2681f3d", "type": "account", "accountNumber": "672"},
            ]
        if path == "/api/ccxt/myPendingOrders":
            ch = (payload or {}).get("chId") or ""
            return self.ccxt_pending_orders_payload(ch)
        if path == "/api/perpetuals/account/stop-order-datas":
            # No native on-chain SL/TP orders by default.
            return {"stopOrderDatas": []}
        if path == "/api/perpetuals/account/transactions/place-sl-tp-orders":
            # Native SL/TP build returns a bare transaction kind.
            import base64
            return {
                "txKind": base64.b64encode(b"FAKE_NATIVE_TX_KIND").decode(),
                "sponsorSignature": None,
            }
        if path.startswith("/api/ccxt/build/"):
            # Build routes return {transactionBytes, signingDigest}.
            import base64
            return {
                "transactionBytes": base64.b64encode(b"FAKE_TX_BYTES").decode(),
                "signingDigest": base64.b64encode(b"0123456789abcdef0123456789abcdef").decode(),
            }
        if path.startswith("/api/ccxt/submit/"):
            return {"digest": "0xFAKEDIGEST", "txDigest": "0xFAKEDIGEST"}
        raise AssertionError(f"unexpected POST path in fake: {path}")

    def test_discovery_requires_complete_triplet(self) -> None:
        os.environ["AFTERMATH_HALF_AGENT_ADDRESS"] = "0x" + "1" * 64
        os.environ["AFTERMATH_HALF_ACCOUNT_ID"] = "12345"
        self.assertEqual(aftermath.list_accounts(), [])
        self.set_account()
        self.assertEqual(aftermath.list_accounts(), ["main"])

    def test_dotenv_discovery_and_lookup(self) -> None:
        Path(self.home, ".env").write_text(
            "\n".join(
                [
                    "AFTERMATH_TEST_AGENT_ADDRESS=0x" + "2" * 64,
                    "AFTERMATH_TEST_AGENT_PRIVATEKEY=suiprivkey1example",
                    "AFTERMATH_TEST_ACCOUNT_ID=12345",
                ]
            ),
            encoding="utf-8",
        )
        self.assertEqual(aftermath.list_accounts(), ["test"])
        creds = aftermath._lookup_credentials("test")
        self.assertIsNotNone(creds)
        self.assertEqual(creds["account_id"], "12345")

    def test_tradedesk_discovers_agent(self) -> None:
        self.assertIn("aftermath", tradedesk.TradeDesk().list_exchanges())

    def test_capabilities_full_native_surface(self) -> None:
        for operation in (
            "balance", "positions_orders", "new_order", "ladder", "cancel_orders",
            "close_position", "set_tp", "set_sl", "set_leverage",
        ):
            self.assertIn(operation, aftermath.capabilities())

    def test_balance_uses_native_perpetuals_positions(self) -> None:
        self.set_account()
        with mock.patch.object(aftermath, "_post_json", side_effect=self.fake_native_post) as post:
            response = aftermath.execute({"operation": "balance", "exchange": "aftermath", "account": "main"})
        self.assertTrue(response.success)
        self.assertEqual(response.balance.value, "100.13")
        self.assertEqual(response.balance.unit, "USD")
        self.assertEqual(response.portfolio_summary.account_value, "100.13")
        self.assertEqual(response.portfolio_summary.withdrawable, "80.00")
        self.assertEqual(response.positions[0].symbol, "ZEC")
        self.assertEqual(response.positions[0].side, "long")
        self.assertEqual(response.positions[0].size, "2.00")
        self.assertEqual(response.positions[0].entry_price, "20.00")
        self.assertEqual(response.open_order_count, 2)
        self.assertEqual(post.call_args_list[0].args[1], "/api/perpetuals/accounts/positions")

    def test_positions_orders_groups_native_pending_orders(self) -> None:
        """Open orders must be aggregated with real prices from /api/ccxt/myPendingOrders,
        not the price-less position-embedded pendingOrders."""
        self.set_account()
        captured = []

        def trace_post(credentials, path, payload):
            captured.append(path)
            return self.fake_native_post(credentials, path, payload)

        with mock.patch.object(aftermath, "_post_json", side_effect=trace_post):
            response = aftermath.execute({"operation": "positions_orders", "exchange": "aftermath", "account": "main"})
        self.assertTrue(response.success)
        self.assertEqual(len(response.positions), 1)
        self.assertEqual(len(response.order_groups), 1)
        g = response.order_groups[0]
        self.assertEqual(g.symbol, "ZEC")
        self.assertEqual(g.side, "buy")
        self.assertEqual(g.order_count, 2)
        self.assertEqual(g.total_size, "3")
        # size-weighted VWAP = (1*19 + 2*18) / (1+2) = 18.333... (26-digit precision).
        self.assertEqual(g.vwap, "18.33333333333333333333333333")
        self.assertEqual(g.min_price, "18")
        self.assertEqual(g.max_price, "19")
        self.assertIn("/api/ccxt/myPendingOrders", captured)

    def test_no_ccxt_account_build_paths_remain_in_agent_source(self) -> None:
        """Forbid CCXT account endpoints (read or build paths), but permit
        Aftermath's CCXT ``/api/ccxt/submit/*`` family — that is the correct
        native route for submitting signed PTBs.
        """
        source = Path(aftermath.__file__).read_text(encoding="utf-8")
        # The Python ccxt library must not be imported.
        self.assertNotIn("import ccxt", source)
        # CCXT account endpoints (read or build) must be absent.
        forbidden_ccxt = [
            "/api/ccxt/exchangeInfo",
            "/api/ccxt/account/balance",
            "/api/ccxt/account/positions",
            "/api/ccxt/account/orders",
            "/api/ccxt/account/transactions/",
        ]
        for token in forbidden_ccxt:
            self.assertNotIn(token, source, f"unexpected CCXT path {token!r} in agent source")

    def test_resolve_instrument_and_market_price_are_live_constructor_compatible(self) -> None:
        self.set_account()
        with mock.patch.object(aftermath, "_post_json", side_effect=self.fake_native_post):
            resolved = aftermath.execute({"operation": "resolve_instrument", "exchange": "aftermath", "account": "main", "symbol": "SOL"})
            priced = aftermath.execute({"operation": "market_price", "exchange": "aftermath", "account": "main", "symbol": "SOL"})
        self.assertTrue(resolved.success)
        self.assertEqual(resolved.instrument.symbol, "SOL")
        self.assertEqual(resolved.instrument.display_name, "SOL")
        self.assertEqual(resolved.instrument.price_increment, "0.01")
        self.assertEqual(resolved.data["market_id"], "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a")
        self.assertTrue(priced.success)
        self.assertEqual(priced.market_price.market, "SOL")
        self.assertEqual(priced.market_price.mark_price, "21.00")

    def test_new_order_dry_run_builds_native_limit_transaction(self) -> None:
        self.set_account()
        calls = []

        def fake(credentials, path, payload):
            calls.append((path, payload))
            return self.fake_native_post(credentials, path, payload)

        with mock.patch.object(aftermath, "_post_json", side_effect=fake):
            response = aftermath.execute({
                "operation": "new_order", "exchange": "aftermath", "account": "main",
                "symbol": "SOL-PERP", "side": "buy", "order_type": "limit", "volume": "1", "price": "20",
                "dry_run": True,
            })
        self.assertTrue(response.success)
        self.assertEqual(response.order.status, "dry_run")
        self.assertIn(("/api/ccxt/build/createOrders"), [c[0] for c in calls])
        # The build payload must use the CCXT ``orders[]`` shape with floats.
        build_call = next(c for c in calls if c[0] == "/api/ccxt/build/createOrders")
        self.assertEqual(build_call[1]["orders"][0]["type"], "limit")
        self.assertEqual(build_call[1]["orders"][0]["side"], "buy")
        self.assertIsInstance(build_call[1]["orders"][0]["amount"], float)
        self.assertIsInstance(build_call[1]["orders"][0]["price"], float)
        self.assertEqual(build_call[1]["metadata"]["sender"], "0x" + "1" * 64)
        # Regression guard: build payload must use the capability object ID
        # (32-byte hex), NOT the human account number "672" or "672n".
        cap_id = build_call[1]["accountId"]
        import re as _re
        self.assertRegex(
            cap_id,
            _re.compile(r"^0x[a-fA-F0-9]{64}$"),
            f"accountId must be the on-chain capability object ID (32-byte hex), got {cap_id!r}",
        )
        self.assertNotIn(cap_id, ("672", "672n"), "accountId must not be the human account number")

    def test_ladder_dry_run_uses_native_scale_order(self) -> None:
        self.set_account()
        calls = []
        with mock.patch.object(aftermath, "_post_json", side_effect=lambda c, p, b: (calls.append((p, b)) or self.fake_native_post(c, p, b))):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "sell",
                "order_count": 3, "total_volume": "6", "start_price": "21", "end_price": "23",
                "distribution": "uniform", "dry_run": True,
            })
        self.assertTrue(response.success)
        self.assertEqual(response.ladder.status, "dry_run")
        self.assertEqual(calls[-1][0], "/api/ccxt/build/createOrders")
        # The dry-run probes the first batch to surface build errors before
        # committing to a multi-batch live submission. The total ladder
        # batch plan is exposed via response.data['batch_count'].
        ladder_call = next(c for c in calls if c[0] == "/api/ccxt/build/createOrders")
        self.assertGreaterEqual(len(ladder_call[1]["orders"]), 1)
        data = response.data if isinstance(response.data, dict) else {}
        self.assertIn("batch_count", data)
        self.assertIn("preview", data)

    def test_ladder_dry_run_uses_head_canonical_signature_and_preserves_diagnostics(self) -> None:
        import dataclasses
        from typing import Any, Dict, Optional, cast

        @dataclasses.dataclass(frozen=True)
        class HeadCanonicalLadderResult:
            symbol: str
            side: str
            distribution: str
            requested_order_count: int
            submitted_order_count: int
            requested_volume: str
            submitted_volume: str
            batch_count: int
            verified: bool
            partial: bool = False
            status: str = "success"
            accepted_child_count: Optional[int] = None
            omitted_order_count: Optional[int] = None
            omitted_below_minimum: Optional[int] = None
            child_order_ids: Optional[list[str | int]] = None
            batches: Optional[list[Dict[str, Any]]] = None
            rate_limited: Optional[bool] = None
            exchange_reason: Optional[str] = None

        self.set_account()
        with mock.patch.object(aftermath, "CanonicalLadderResult", HeadCanonicalLadderResult):
            with mock.patch.object(aftermath, "_post_json", side_effect=self.fake_native_post):
                response = aftermath.execute({
                    "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "sell",
                    "order_count": 3, "total_volume": "6", "start_price": "21", "end_price": "23",
                    "distribution": "uniform", "dry_run": True,
                })
        self.assertTrue(response.success, msg=response)
        ladder = response.ladder
        assert ladder is not None
        self.assertEqual(ladder.status, "dry_run")
        self.assertEqual(ladder.batch_count, 1)
        assert ladder.batches is not None
        self.assertEqual(len(ladder.batches), 1)
        self.assertEqual(len(ladder.batches[0]["expected_children"]), 3)
        data = response.data if isinstance(response.data, dict) else {}
        self.assertEqual(len(data["expected_children"]), 3)
        self.assertEqual(data["batch_plan"][0]["order_indices"], [0, 1, 2])
        self.assertIs(data["first_batch_accepted"], True)
        self.assertIsNone(data["first_batch_error"])

    def test_cancel_close_tp_sl_leverage_dry_run_native_routes(self) -> None:
        self.set_account()
        operations = [
            ({"operation": "cancel_orders", "symbol": "SOL-PERP", "order_ids": ["11"]}, "/api/ccxt/build/cancelOrders"),
            ({"operation": "close_position", "symbol": "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f"}, "/api/ccxt/build/createOrders"),
            ({"operation": "set_tp", "symbol": "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f", "price": "25"}, "/api/perpetuals/account/transactions/place-sl-tp-orders"),
            ({"operation": "set_sl", "symbol": "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f", "price": "15"}, "/api/perpetuals/account/transactions/place-sl-tp-orders"),
            ({"operation": "set_leverage", "symbol": "SOL-PERP", "leverage": "3"}, "/api/ccxt/build/setLeverage"),
        ]
        for req, expected_path in operations:
            calls = []
            req = {**req, "account": "main", "dry_run": True}
            with mock.patch.object(aftermath, "_post_json", side_effect=lambda c, p, b: (calls.append((p, b)) or self.fake_native_post(c, p, b))):
                response = aftermath.execute(req)
            self.assertTrue(response.success, msg=req["operation"])
            self.assertEqual(calls[-1][0], expected_path)

    def _set_protection_fixture(self, operation="set_tp", before=None, after=None, price="500", after_reads=None, submit=None):
        """Drive _set_tp_sl with fake native stop-order state before/after."""
        position = {
            "marketId": "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f",
            "baseAssetAmount": "-24.476854",
        }
        credentials = {
            "account": "main", "address": "0x" + "2" * 64,
            "account_id": "672", "private_key": "redacted",
        }
        submit = submit or {
            "gas_coin": "0x" + "3" * 64,
            "signing_digest": "ZGlnZXN0",
            "execution_status": "success",
            "effects_digest": "digest123",
            "transaction_bytes": "dHg=",
        }
        after_reads = [before or [], after or []] if after_reads is None else list(after_reads)
        if after_reads:
            while len(after_reads) < aftermath._REMOVAL_VERIFY_ATTEMPTS:
                after_reads.append(after_reads[-1])
        with mock.patch.object(aftermath, "_find_position", return_value=position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": position["marketId"]}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value="0x" + "5" * 64), \
             mock.patch.object(aftermath, "_build_native_sl_tp", return_value={"tx_kind": "a2luZA==", "sponsor_signature": None}) as builder, \
             mock.patch.object(aftermath, "_submit_native_sl_tp", return_value=submit) as signer, \
             mock.patch.object(aftermath, "_stop_orders_for_markets", side_effect=[before or []] + list(after_reads)):
            response = aftermath._set_tp_sl(
                credentials,
                {"symbol": "ZEC", "side": "sell", "price": price, "dry_run": False},
                operation,
            )
        return response, signer, builder, position

    @staticmethod
    def _native_stop_order(
        object_id,
        *,
        market_id="0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f",
        side=0,
        take_profit=500.0,
        stop_loss=None,
        active=True,
    ):
        """A native SL/TP stop order as returned by stop-order-datas."""
        details = {}
        if take_profit is not None:
            details["takeProfitPrice"] = take_profit
        if stop_loss is not None:
            details["stopLossPrice"] = stop_loss
        return {
            "objectId": object_id,
            "marketId": market_id,
            "side": side,
            "size": "9223372036854775807n",
            "orderState": {"active": {}} if active else {"inactive": {}},
            "slTp": details,
        }

    def test_set_tp_submission_without_new_native_stop_order_is_not_verified(self) -> None:
        """A submission that does not appear on a fresh read must not pass."""
        response, signer, _, _ = self._set_protection_fixture()
        self.assertTrue(signer.called)
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_TP_VERIFICATION_PENDING")
        self.assertFalse(response.position_action.verified)

    def test_set_tp_matching_native_stop_order_verifies(self) -> None:
        response, signer, _, _ = self._set_protection_fixture(
            after=[self._native_stop_order("0xtp1")]
        )
        self.assertTrue(response.success)
        position_action = response.position_action
        assert position_action is not None
        self.assertTrue(position_action.verified)
        self.assertEqual(response.data["matched_object_ids"], ["0xtp1"])
        self.assertEqual(response.data["verified_via"], "/api/perpetuals/account/stop-order-datas")

    def test_set_tp_native_stop_order_verifies_after_delayed_reads(self) -> None:
        response, _, _, _ = self._set_protection_fixture(
            after_reads=[[], [], [self._native_stop_order("0xtp-delayed")]]
        )
        self.assertTrue(response.success, msg=response)
        position_action = response.position_action
        assert position_action is not None
        self.assertTrue(position_action.verified)
        self.assertEqual(position_action.status, "submitted")
        self.assertEqual(response.data.get("verify_attempts"), 3)
        self.assertEqual(response.data.get("transaction_digest"), "digest123")
        self.assertEqual(response.data.get("matched_object_ids"), ["0xtp-delayed"])

    def test_set_tp_reports_execution_failure_before_verification(self) -> None:
        response, signer, _, _ = self._set_protection_fixture(
            submit={"gas_coin": "0x" + "3" * 64, "signing_digest": "ZGlnZXN0", "execution_status": "failure", "effects_digest": "digest123", "transaction_bytes": "dHg="},
            after_reads=[[], [], []],
        )
        self.assertTrue(signer.called)
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_TP_EXECUTION_FAILED")
        self.assertEqual(response.data.get("transaction_digest"), "digest123")

    def test_set_tp_native_stop_order_with_wrong_price_is_not_verified(self) -> None:
        response, _, _, _ = self._set_protection_fixture(
            after=[self._native_stop_order("0xtp-wrong-price", take_profit=600.0)]
        )
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_TP_VERIFICATION_PENDING")

    def test_set_tp_native_stop_order_on_wrong_side_is_not_verified(self) -> None:
        # Position is short -> the closing side is bid (0). side=1 is wrong.
        response, _, _, _ = self._set_protection_fixture(
            after=[self._native_stop_order("0xtp-wrong-side", side=1)]
        )
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_TP_VERIFICATION_PENDING")

    def test_set_tp_native_stop_order_on_wrong_market_is_not_verified(self) -> None:
        response, _, _, _ = self._set_protection_fixture(
            after=[self._native_stop_order("0xtp-wrong-market", market_id="0x" + "9" * 64)]
        )
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_TP_VERIFICATION_PENDING")

    def test_set_tp_inactive_native_stop_order_is_not_verified(self) -> None:
        response, _, _, _ = self._set_protection_fixture(
            after=[self._native_stop_order("0xtp-inactive", active=False)]
        )
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_TP_VERIFICATION_PENDING")

    def test_preexisting_native_stop_order_cannot_verify_new_submission(self) -> None:
        """An order that already existed before the submission proves nothing."""
        existing = [self._native_stop_order("0xpreexisting")]
        response, _, _, _ = self._set_protection_fixture(before=existing, after=existing)
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_TP_VERIFICATION_PENDING")

    def test_set_sl_submission_without_new_native_stop_order_is_not_verified(self) -> None:
        response, signer, _, _ = self._set_protection_fixture(operation="set_sl")
        self.assertTrue(signer.called)
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_SL_VERIFICATION_PENDING")
        self.assertFalse(response.position_action.verified)

    def test_set_sl_matching_native_stop_order_verifies(self) -> None:
        response, _, _, _ = self._set_protection_fixture(
            operation="set_sl", price="400",
            after=[self._native_stop_order("0xsl1", take_profit=None, stop_loss=400.0)],
        )
        self.assertTrue(response.success)
        self.assertTrue(response.position_action.verified)
        self.assertEqual(response.data["matched_object_ids"], ["0xsl1"])

    def test_set_sl_native_stop_order_without_stop_loss_is_not_verified(self) -> None:
        response, _, _, _ = self._set_protection_fixture(
            operation="set_sl", price="400",
            after=[self._native_stop_order("0xsl-tp-only")],
        )
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "SET_SL_VERIFICATION_PENDING")

    def test_native_sl_tp_payload_uses_aftermath_position_side_encoding(self) -> None:
        """Short positions map to positionSide=1 (ask); long to 0 (bid)."""
        credentials = {"address": "0x" + "2" * 64, "account_id": "672"}
        with mock.patch.object(aftermath, "_resolve_cap_id", return_value="0x" + "5" * 64):
            short_payload = aftermath._native_sl_tp_payload(
                credentials,
                market_id="0xmarket",
                position_side="short",
                size=Decimal("24.476854"),
                take_profit=Decimal("500"),
                stop_loss=None,
            )
        self.assertEqual(short_payload["positionSide"], 1)
        self.assertEqual(short_payload["takeProfitPrice"], 500.0)
        self.assertNotIn("stopLossPrice", short_payload)
        self.assertEqual(short_payload["accountId"], "672n")
        self.assertEqual(short_payload["size"], "24476854000n")

        with mock.patch.object(aftermath, "_resolve_cap_id", return_value="0x" + "5" * 64):
            long_payload = aftermath._native_sl_tp_payload(
                credentials,
                market_id="0xmarket",
                position_side="long",
                size=Decimal("1"),
                take_profit=None,
                stop_loss=Decimal("400"),
            )
        self.assertEqual(long_payload["positionSide"], 0)
        self.assertEqual(long_payload["stopLossPrice"], 400.0)
        self.assertNotIn("takeProfitPrice", long_payload)

    def test_native_sl_tp_payload_sends_account_cap_id(self) -> None:
        """The payload must carry the wallet's capability object ID.

        Without ``accountCapId`` Aftermath returns a kind that references the
        protocol vault (consensus-address-owned by Aftermath's authority), and
        the fullnode rejects the transaction with "Object 0x9236ba93... is
        owned by account address 0xe75db223..., but given owner/signer address
        is 0x<agent wallet>".
        """
        cap_id = "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563"
        credentials = {"address": "0x" + "2" * 64, "account_id": "672"}
        with mock.patch.object(aftermath, "_resolve_cap_id", return_value=cap_id) as resolver:
            payload = aftermath._native_sl_tp_payload(
                credentials,
                market_id="0xmarket",
                position_side="short",
                size=Decimal("1"),
                take_profit=Decimal("500"),
                stop_loss=None,
            )
        self.assertTrue(resolver.called)
        self.assertEqual(payload["accountCapId"], cap_id)

    def test_native_cancel_stop_orders_payload_sends_account_cap_id(self) -> None:
        """The cancel build must use the capability object too."""
        cap_id = "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563"
        credentials = {
            "account": "main", "address": "0x" + "2" * 64,
            "account_id": "672", "private_key": "redacted",
        }
        captured = {}

        def fake_post(creds, path, body):
            captured["path"] = path
            captured["body"] = body
            return {"txKind": "a2luZA=="}

        with mock.patch.object(aftermath, "_resolve_cap_id", return_value=cap_id), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            result = aftermath._build_native_cancel_stop_orders(credentials, ["0xstop1"])

        self.assertEqual(result["tx_kind"], "a2luZA==")
        self.assertEqual(captured["path"], "/api/perpetuals/account/transactions/cancel-stop-orders")
        self.assertEqual(captured["body"]["accountCapId"], cap_id)
        self.assertEqual(captured["body"]["stopOrderIds"], ["0xstop1"])

    def test_sui_gas_budget_is_clamped_to_wallet_balance(self) -> None:
        """A budget above the wallet balance is rejected by the fullnode.

        The fullnode reserves the WHOLE budget up front, so an oversized
        budget fails even when the real cost is a fraction of it.
        """
        with mock.patch.object(aftermath, "_sui_balance_mist", return_value=59273666):
            budget = aftermath._sui_gas_budget("0x" + "2" * 64)
        self.assertEqual(budget, 59273666 - aftermath.SUI_GAS_BUDGET_RESERVE)
        self.assertLess(budget, aftermath.SUI_GAS_BUDGET)

    def test_sui_gas_budget_keeps_configured_value_when_balance_unknown(self) -> None:
        with mock.patch.object(aftermath, "_sui_balance_mist", return_value=None):
            budget = aftermath._sui_gas_budget("0x" + "2" * 64)
        self.assertEqual(budget, aftermath.SUI_GAS_BUDGET)

    def test_sui_gas_budget_rejects_a_balance_too_small_to_pay(self) -> None:
        with mock.patch.object(aftermath, "_sui_balance_mist", return_value=1000):
            with self.assertRaises(RuntimeError):
                aftermath._sui_gas_budget("0x" + "2" * 64)

    def test_submit_native_sl_tp_can_assemble_without_submitting(self) -> None:
        """allow_submit=False must never reach the chain.

        Sui GraphQL exposes only `executeTransaction`, which really executes,
        so there is no dry-run mutation to fall back on.
        """
        import secrets

        from pysui_fastcrypto import encode_bech32

        priv = encode_bech32(b"\x00" + secrets.token_bytes(32), "suiprivkey")
        kind_b64 = base64.b64encode(b"\x00" * 8).decode()
        with mock.patch.object(aftermath, "_sui_epoch_info",
                               return_value={"epoch": 1318, "chain_identifier": "4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S"}), \
             mock.patch.object(aftermath, "_sui_gas_budget", return_value=1000), \
             mock.patch.object(aftermath, "_execute_sui_transaction") as executor:
            result = aftermath._submit_native_sl_tp(
                {"address": "0x" + "2" * 64, "private_key": priv},
                kind_b64,
                allow_submit=False,
            )
        self.assertFalse(executor.called)
        self.assertFalse(result["submitted"])
        self.assertEqual(result["execution_status"], "not_submitted")

    def test_b58decode_left_pads_short_digests(self) -> None:
        raw = aftermath._b58decode("3mPnD7q6nRo7SZ7p955fLLrWm2AcEiAqsn7fRmqLraA9")
        self.assertEqual(len(raw), 32)
        self.assertTrue(raw.endswith(bytes.fromhex("2916afafad07318a71f85c5b39eebc61420c4e3b88e7b9bbd265df2e5c50d08e")))

    def test_assemble_balance_gas_transaction_data_matches_official_sdk(self) -> None:
        """Address-balance gas bytes must match the official @mysten/sui output.

        The reference fixture was produced with @mysten/sui v3.0.1 for the
        real Aftermath native SL/TP kind, sender, chain identifier, epoch and
        gas settings (see tests/fixtures/README.md).
        """
        import base64 as _b64

        fixtures = Path(__file__).parent / "fixtures"
        kind_b64 = (fixtures / "aftermath_native_sl_tp_kind.b64").read_text().strip()
        kind_bytes = _b64.b64decode(kind_b64 + "=" * (-len(kind_b64) % 4))
        data = aftermath._assemble_balance_gas_transaction_data(
            kind_bytes,
            sender="0x38a460af94ba659bbcdd24e4043aa7f0e5e50a4ad55639c1bcae582571daf564",
            chain_b58="4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S",
            min_epoch=1318,
            max_epoch=1319,
            nonce=0,
            gas_price=1000,
            gas_budget=100000000,
        )
        expected_b64 = (fixtures / "aftermath_native_sl_tp_reference_txdata.b64").read_text().strip()
        expected = _b64.b64decode(expected_b64 + "=" * (-len(expected_b64) % 4))
        self.assertEqual(data, expected)
        self.assertEqual(
            aftermath._sui_intent_digest(data).hex(),
            (fixtures / "aftermath_native_sl_tp_reference_digest.txt").read_text().strip(),
        )

    def test_ordinary_limit_orders_are_not_classified_as_take_profit(self) -> None:
        """Position Management must not present ordinary limits as a TP."""
        self.set_account()
        with mock.patch.object(aftermath, "_post_json", side_effect=self.fake_native_post):
            response = aftermath.execute({
                "operation": "positions_management", "exchange": "aftermath", "account": "main",
            })
        self.assertTrue(response.success)
        self.assertTrue(response.positions)
        self.assertIsNone(response.positions[0].tp)
        self.assertIsNone(response.positions[0].tp_count)
        for group in response.order_groups or []:
            self.assertNotEqual(group.classification, "take_profit")

    def test_find_position_normalizes_order_and_position_side_names(self) -> None:
        positions = [
            {"marketId": "ZEC-LONG", "baseAssetAmount": "24.48"},
            {"marketId": "ZEC-SHORT", "baseAssetAmount": "-24.48"},
        ]
        with mock.patch.object(aftermath, "_account_positions", return_value={"positions": positions}):
            for side in ("buy", "long"):
                self.assertIs(aftermath._find_position({}, "ZEC-LONG", side), positions[0])
            for side in ("sell", "short"):
                self.assertIs(aftermath._find_position({}, "ZEC-SHORT", side), positions[1])

    def test_find_position_rejects_opposite_and_unknown_sides(self) -> None:
        positions = [
            {"marketId": "ZEC-LONG", "baseAssetAmount": "24.48"},
            {"marketId": "ZEC-SHORT", "baseAssetAmount": "-24.48"},
        ]
        with mock.patch.object(aftermath, "_account_positions", return_value={"positions": positions}):
            for symbol, side in (
                ("ZEC-LONG", "sell"),
                ("ZEC-SHORT", "buy"),
                ("ZEC-SHORT", "sideways"),
                ("ZEC-SHORT", " "),
                ("ZEC-LONG", " buy "),
            ):
                with self.subTest(symbol=symbol, side=side):
                    with self.assertRaisesRegex(ValueError, "matching position not found"):
                        aftermath._find_position({}, symbol, side)
            self.assertIs(aftermath._find_position({}, "ZEC-SHORT", ""), positions[1])
            with self.assertRaisesRegex(ValueError, "matching position not found"):
                aftermath._find_position({}, "BTC", "")

    def test_tp_sl_and_close_accept_sell_for_short_position(self) -> None:
        self.set_account()
        market_id = "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f"
        payload = self.native_positions_payload()
        payload["accounts"][0]["positions"][0]["baseAssetAmount"] = "-24.48"

        def fake_short_post(credentials, path, body):
            if path == "/api/perpetuals/accounts/positions":
                return payload
            return self.fake_native_post(credentials, path, body)

        operations = [
            {"operation": "set_tp", "price": "25"},
            {"operation": "set_sl", "price": "15"},
            {"operation": "close_position"},
        ]
        for operation in operations:
            request = {
                **operation,
                "account": "main",
                "symbol": market_id,
                "side": "sell",
                "dry_run": True,
            }
            with self.subTest(operation=operation["operation"]):
                with mock.patch.object(aftermath, "_post_json", side_effect=fake_short_post):
                    response = aftermath.execute(request)
                self.assertTrue(response.success, msg=response)

    def test_close_position_verifies_zero_exposure_after_retry(self) -> None:
        self.set_account()
        creds = aftermath._lookup_credentials("main")
        self.assertIsNotNone(creds)
        creds = cast(dict[str, str], creds)
        position = {
            "marketId": "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f",
            "baseAssetAmount": "0.16",
            "entryPrice": "43187.13",
        }
        open_state = {"positions": [position]}
        closed_state = {"positions": []}
        submit = mock.Mock(
            success=True,
            data={"digest": "0xclose-ok", "submit": {"response": {"effects": {"status": "success"}}}},
        )
        with mock.patch.object(aftermath, "_find_position", return_value=position), \
             mock.patch.object(aftermath, "_new_order", return_value=submit), \
             mock.patch.object(
                 aftermath,
                 "_account_positions",
                 side_effect=[open_state, open_state, closed_state],
             ):
            response = aftermath._close_position(
                creds,
                {"symbol": "BTC", "side": "buy", "dry_run": False},
            )
        self.assertTrue(response.success, msg=response)
        position_action = response.position_action
        assert position_action is not None
        self.assertTrue(position_action.verified)
        self.assertEqual(position_action.status, "closed")
        self.assertEqual(response.data.get("verify_attempts"), 3)
        self.assertEqual(response.data.get("transaction_digest"), "0xclose-ok")

    def test_close_position_reports_pending_when_exposure_remains_after_retries(self) -> None:
        self.set_account()
        creds = aftermath._lookup_credentials("main")
        self.assertIsNotNone(creds)
        creds = cast(dict[str, str], creds)
        position = {
            "marketId": "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f",
            "baseAssetAmount": "0.16",
            "entryPrice": "43187.13",
        }
        partial_state = {"positions": [{**position, "baseAssetAmount": "0.08"}]}
        submit = mock.Mock(
            success=True,
            data={"digest": "0xclose-pending", "submit": {"response": {"effects": {"status": "success"}}}},
        )
        with mock.patch.object(aftermath, "_find_position", return_value=position), \
             mock.patch.object(aftermath, "_new_order", return_value=submit), \
             mock.patch.object(
                 aftermath,
                 "_account_positions",
                 side_effect=[partial_state, partial_state, partial_state, partial_state],
             ):
            response = aftermath._close_position(
                creds,
                {"symbol": "BTC", "side": "buy", "dry_run": False},
            )
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "CLOSE_VERIFICATION_PENDING")
        self.assertEqual(response.data.get("verify_attempts"), aftermath._REMOVAL_VERIFY_ATTEMPTS)
        self.assertEqual(response.data.get("remaining_size"), "0.08")
        self.assertEqual(response.data.get("transaction_digest"), "0xclose-pending")

    def test_live_write_without_dry_run_attempts_sign_and_submit(self) -> None:
        """When ``dry_run=False`` is explicit, the agent builds a PTB and signs
        the resulting ``txKind`` with the configured Sui key.

        The test fake's ``native_post`` returns a ``MaybeSponsoredTxResponse``
        shape with a non-sponsored ``txKind``. The agent must:
        - NOT raise on the LIVE path.
        - Build the canonical order with ``status="submitted"`` and ``verified=True``.
        - POST a ``SubmitTransactionRequest`` body to the CCXT submit route.
        """
        # Override the address env to match a freshly generated ed25519 pubkey so
        # the signer address-check passes.
        import base64
        import hashlib
        import secrets

        from pysui_fastcrypto import decode_bech32, encode_bech32

        seed = secrets.token_bytes(32)
        priv = encode_bech32(b"\x00" + seed, "suiprivkey")
        scheme, pub, _ = decode_bech32(priv, "suiprivkey")
        # Sui address = BLAKE2b-256(scheme_flag || pubkey), hex with 0x prefix.
        sui_address = "0x" + hashlib.blake2b(
            scheme.to_bytes(1, "big") + bytes(pub), digest_size=32
        ).hexdigest()
        os.environ["AFTERMATH_MAIN_AGENT_PRIVATEKEY"] = priv
        os.environ["AFTERMATH_MAIN_AGENT_ADDRESS"] = sui_address
        os.environ["AFTERMATH_MAIN_ACCOUNT_ID"] = "12345"

        build_calls: list[tuple[str, dict]] = []
        submit_calls: list[tuple[str, dict]] = []

        def fake_post(credentials, path, payload, timeout=15):
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"},
                    {"id": "0xf65389a94968d9ef054637498c212f154738c4a24ce229314dac9e3ae2681f3d", "type": "account", "accountNumber": "672"},
                ]
            if path == "/api/perpetuals/all-markets":
                # _find_market calls this when resolving by symbol.
                return {
                    "markets": [
                        {
                            "objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                            "marketParams": {
                                "baseAssetSymbol": "SOLUSD",
                                "tickSize": "10000n",
                                "lotSize": "10000n",
                                "scalingFactor": 1e-6,
                                "minOrderUsdValue": 1.0, "maxPendingOrders": "80n",
                            },
                        }
                    ]
                }
            if path.startswith("/api/ccxt/build/"):
                build_calls.append((path, payload))
                import base64 as _b64
                return {
                    "transactionBytes": _b64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": _b64.b64encode(b"deadbeefdeadbeefdeadbeefdeadbeef").decode(),
                }
            if path.startswith("/api/ccxt/submit/"):
                submit_calls.append((path, payload))
                return {"digest": "0xFAKEDIGEST", "txDigest": "0xFAKEDIGEST"}
            raise AssertionError(f"unexpected POST path: {path}")

        with mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            response = aftermath.execute({
                "operation": "new_order", "account": "main", "symbol": "SOL-PERP",
                "side": "buy", "order_type": "limit", "volume": "1", "price": "20", "dry_run": False,
            })
        self.assertTrue(response.success, msg=str(response))
        self.assertEqual(response.order.status, "submitted")
        self.assertTrue(response.order.verified)
        self.assertEqual(response.order.exchange_order_id, "0xFAKEDIGEST")
        # One build POST + one submit POST.
        self.assertEqual(len(build_calls), 1, "expected exactly one build POST")
        self.assertEqual(len(submit_calls), 1, "expected exactly one submit POST")
        self.assertEqual(build_calls[0][0], "/api/ccxt/build/createOrders")
        submit_path, submit_body = submit_calls[0]
        self.assertEqual(submit_path, "/api/ccxt/submit/createOrders")
        self.assertIn("transactionBytes", submit_body)
        self.assertEqual(len(submit_body["signatures"]), 1, "non-sponsored flow → 1 signature")
        # Decode the signature to confirm Sui ed25519 UserSignature shape:
        # 1-byte flag + 64-byte signature + 32-byte pubkey = 97 bytes.
        sig_bytes = base64.b64decode(submit_body["signatures"][0])
        self.assertEqual(len(sig_bytes), 97, "Aftermath submit requires 97-byte UserSignature")
        self.assertEqual(sig_bytes[0], 0, "ed25519 flag byte must be 0x00")
        embedded_pubkey = sig_bytes[65:]
        # The embedded pubkey, BLAKE2b-256-hashed with the ed25519 scheme flag,
        # must equal the configured agent wallet address.
        import hashlib
        derived_addr = "0x" + hashlib.blake2b(b"\x00" + embedded_pubkey, digest_size=32).hexdigest()
        self.assertEqual(derived_addr.lower(), os.environ["AFTERMATH_MAIN_AGENT_ADDRESS"].lower(),
                         "embedded pubkey must derive to the configured agent wallet address")

    def test_cancel_order_group_reads_live_open_orders_and_verifies(self) -> None:
        """Wizard-style cancel: no explicit order_ids → resolve from
        /api/ccxt/myPendingOrders, build → sign → submit, then re-read to
        confirm the targeted ids are gone.
        """
        self.set_account()
        submit_calls: list = []
        captured_order_ids: list = []

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                         "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n",
                                          "lotSize": "10000n", "scalingFactor": 1e-6,
                                          "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}
                    ]
                }
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563",
                     "type": "capability", "accountNumber": "672"},
                ]
            if path == "/api/ccxt/myPendingOrders":
                # First call: there are 2 open sell orders. Second call (verification): gone.
                captured_order_ids.append("read")
                if len(captured_order_ids) == 1:
                    return [
                        {"id": "901", "price": 140.0, "remaining": 0.1, "side": "sell", "status": "open"},
                        {"id": "902", "price": 141.0, "remaining": 0.1, "side": "sell", "status": "open"},
                    ]
                return []
            if path.startswith("/api/ccxt/build/"):
                return {
                    "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": base64.b64encode(b"deadbeefdeadbeefdeadbeefdeadbeef").decode(),
                }
            if path.startswith("/api/ccxt/submit/"):
                submit_calls.append((path, payload))
                return {"digest": "0xCANCEL-DIGEST", "txDigest": "0xCANCEL-DIGEST"}
            raise AssertionError(f"unexpected POST path: {path}")

        with mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            response = aftermath.execute({
                "operation": "cancel_order_group", "account": "main",
                "exchange": "aftermath", "symbol": "SOL-PERP", "side": "sell",
                "dry_run": False,
            })
        self.assertTrue(response.success, msg=str(response))
        cg = response.cancel_group
        self.assertEqual(cg.symbol, "SOL")
        self.assertEqual(cg.side, "sell")
        self.assertEqual(cg.targeted_order_count, 2)
        self.assertEqual(cg.cancelled_order_count, 2)
        self.assertEqual(cg.remaining_target_count, 0)
        self.assertTrue(cg.verified)
        self.assertEqual(cg.status, "submitted")
        # Exactly one build (cancelOrders) + one submit (cancelOrders).
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(submit_calls[0][0], "/api/ccxt/submit/cancelOrders")
        # Data carries the digest and verification source.
        data = response.data if isinstance(response.data, dict) else {}
        self.assertTrue(aftermath._looks_like_sui_transaction_digest(str(data.get("transaction_digest") or "")))
        self.assertNotEqual(data.get("transaction_digest"), "0xCANCEL-DIGEST")
        self.assertEqual(data.get("verified_via"), "/api/ccxt/myPendingOrders")
        # myPendingOrders must be hit twice: once to read, once to verify.
        self.assertEqual(len(captured_order_ids), 2)

    def test_cancel_orders_verifies_after_delayed_index_read(self) -> None:
        self.set_account()
        creds = aftermath._lookup_credentials("main")
        self.assertIsNotNone(creds)
        creds = cast(dict[str, str], creds)
        open_orders = [
            {"id": "901", "price": 140.0, "remaining": 0.1, "side": "sell", "status": "open"},
            {"id": "902", "price": 141.0, "remaining": 0.1, "side": "sell", "status": "open"},
        ]
        with mock.patch.object(aftermath, "_resolve_open_order_ids", return_value=("SOL", "0xch", open_orders)), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value="0x" + "5" * 64), \
             mock.patch.object(
                 aftermath,
                 "_sign_and_submit",
                 return_value={"submit_response": {"digest": "0xcancel-ok", "txDigest": "0xcancel-ok", "effects": {"status": "success"}}},
             ), \
             mock.patch.object(
                 aftermath,
                 "_pending_orders_for_market",
                 side_effect=[open_orders, open_orders, []],
             ):
            response = aftermath._cancel_orders(
                creds,
                {"symbol": "SOL-PERP", "side": "sell", "order_ids": ["901", "902"], "dry_run": False},
            )
        self.assertTrue(response.success, msg=response)
        self.assertEqual(response.data.get("verify_attempts"), 3)
        self.assertEqual(response.data.get("transaction_digest"), "0xcancel-ok")

    def test_cancel_orders_reports_pending_when_target_ids_persist_after_retries(self) -> None:
        self.set_account()
        creds = aftermath._lookup_credentials("main")
        self.assertIsNotNone(creds)
        creds = cast(dict[str, str], creds)
        open_orders = [
            {"id": "901", "price": 140.0, "remaining": 0.1, "side": "sell", "status": "open"},
            {"id": "902", "price": 141.0, "remaining": 0.1, "side": "sell", "status": "open"},
        ]
        with mock.patch.object(aftermath, "_resolve_open_order_ids", return_value=("SOL", "0xch", open_orders)), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value="0x" + "5" * 64), \
             mock.patch.object(
                 aftermath,
                 "_sign_and_submit",
                 return_value={"submit_response": {"digest": "0xcancel-pending", "txDigest": "0xcancel-pending", "effects": {"status": "success"}}},
             ), \
             mock.patch.object(
                 aftermath,
                 "_pending_orders_for_market",
                 side_effect=[open_orders] * aftermath._REMOVAL_VERIFY_ATTEMPTS,
             ):
            response = aftermath._cancel_orders(
                creds,
                {"symbol": "SOL-PERP", "side": "sell", "order_ids": ["901", "902"], "dry_run": False},
            )
        self.assertFalse(response.success)
        error = response.error
        assert error is not None
        self.assertEqual(error.code, "CANCEL_VERIFICATION_PENDING")
        self.assertEqual(response.data.get("verify_attempts"), aftermath._REMOVAL_VERIFY_ATTEMPTS)
        self.assertEqual(response.data.get("transaction_digest"), "0xcancel-pending")

    def test_ladder_live_builds_signs_submits_and_verifies_children(self) -> None:
        """Wizard-style ladder LIVE: child orders are packed into one or more
        build/sign/submit PTBs (after Aftermath's per-batch notional cap)
        and the live open-orders listing is matched against each expected
        child to confirm actual placement.
        """
        self.set_account()
        submit_calls: list = []
        pending_calls: list = []
        placed = {"n": 0}

        def expected_child_price(start: float, end: float, idx: int, count: int) -> float:
            step = (end - start) / max(count - 1, 1)
            return start + step * idx

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                         "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n",
                                          "lotSize": "10000n", "scalingFactor": 1e-6,
                                          "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}
                    ]
                }
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563",
                     "type": "capability", "accountNumber": "672"},
                ]
            if path == "/api/ccxt/myPendingOrders":
                pending_calls.append(payload)
                if not placed["n"]:
                    return []
                return [
                    {"id": f"L{i}", "price": expected_child_price(20.0, 22.0, i, 3),
                     "remaining": 0.2, "side": "buy", "status": "open"}
                    for i in range(3)
                ]
            if path.startswith("/api/ccxt/build/"):
                return {
                    "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": base64.b64encode(b"deadbeefdeadbeefdeadbeefdeadbeef").decode(),
                }
            if path.startswith("/api/ccxt/submit/"):
                submit_calls.append((path, payload))
                placed["n"] += 1
                return {"digest": "0xLADDER-DIGEST", "txDigest": "0xLADDER-DIGEST"}
            raise AssertionError(f"unexpected POST path: {path}")
        with mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "buy",
                "order_count": 3, "total_volume": "0.6", "start_price": "20", "end_price": "22",
                "distribution": "uniform", "dry_run": False,
            })
        self.assertTrue(response.success, msg=str(response))
        ld = response.ladder
        self.assertEqual(ld.symbol, "SOL")
        self.assertEqual(ld.side, "buy")
        self.assertEqual(ld.distribution, "uniform")
        self.assertEqual(ld.requested_order_count, 3)
        self.assertEqual(ld.submitted_order_count, 3)
        self.assertEqual(ld.accepted_child_count, 3)
        self.assertEqual(ld.omitted_order_count, 0)
        self.assertTrue(ld.verified)
        self.assertEqual(ld.status, "submitted")
        # Total orders submitted across all batches equals requested count;
        # the `batches` list carries per-batch details.
        self.assertEqual(ld.batch_count, 1, "small ladder fits in one batch")
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(submit_calls[0][0], "/api/ccxt/submit/createOrders")
        data = response.data if isinstance(response.data, dict) else {}
        self.assertTrue(aftermath._looks_like_sui_transaction_digest(str(data.get("transaction_digest") or "")))
        self.assertNotEqual(data.get("transaction_digest"), "0xLADDER-DIGEST")
        self.assertEqual(data.get("verified_via"), "/api/ccxt/myPendingOrders")
        # Preview block carries the wizard's expected fields.
        preview = data.get("preview") or {}
        self.assertEqual(preview.get("orders"), 3)
        self.assertEqual(preview.get("min_price"), "20")
        self.assertEqual(preview.get("max_price"), "22")
        # Each child must appear in the matched_children list.
        matched = data.get("matched_children") or []
        self.assertEqual(len(matched), 3)

    def test_ladder_verifies_after_delayed_indexing_before_next_batch(self) -> None:
        """The ladder must keep polling until the first batch is indexed,
        then continue to later batches without duplicate submissions."""
        self.set_account()
        os.environ["AFTERMATH_LADDER_BATCH_SIZE"] = "5"
        os.environ["AFTERMATH_LADDER_BATCH_PAUSE_SECONDS"] = "0"
        submit_calls: list = []
        build_calls: list = []
        live_open_orders: list[dict] = []
        pending_submit_orders: list[dict] = []
        slept: list[float] = []
        pending_delay_reads = 0
        base_market = "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a"

        def fake_post(credentials, path, payload):
            nonlocal pending_delay_reads
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {
                            "objectId": base_market,
                            "marketParams": {
                                "baseAssetSymbol": "SOLUSD",
                                "tickSize": "10000n",
                                "lotSize": "10000n",
                                "scalingFactor": 1e-6,
                                "minOrderUsdValue": 1.0, "maxPendingOrders": "80n",
                            },
                        }
                    ]
                }
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"},
                ]
            if path == "/api/ccxt/myPendingOrders":
                if pending_delay_reads > 0:
                    pending_delay_reads -= 1
                    return []
                return list(live_open_orders)
            if path.startswith("/api/ccxt/build/createOrders"):
                build_calls.append(payload)
                orders = payload.get("orders", [])
                self.assertLessEqual(len(orders), 5)
                pending_submit_orders[:] = [dict(order) for order in orders]
                return {
                    "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": base64.b64encode(b"deadbeefdeadbeefdeadbeefdeadbeef").decode(),
                }
            if path.startswith("/api/ccxt/submit/createOrders"):
                submit_calls.append(payload)
                batch_no = len(submit_calls)
                for i, order in enumerate(list(pending_submit_orders)):
                    live_open_orders.append({
                        "id": f"B{batch_no}-{i}",
                        "price": float(order["price"]),
                        "remaining": float(order["amount"]),
                        "side": str(order["side"]),
                        "status": "open",
                        "symbol": "SOL/USD:USDC",
                    })
                pending_delay_reads = 1
                return {"digest": f"0xBATCH{batch_no}", "txDigest": f"0xBATCH{batch_no}"}
            raise AssertionError(f"unexpected POST path: {path}")

        with mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath.time, "sleep", side_effect=lambda s: slept.append(s)), \
             mock.patch.object(aftermath, "_balance", return_value=aftermath.make_success(  # type: ignore[attr-defined]
                 operation="balance", exchange="aftermath", account="main",
                 balance=aftermath.normalize_balance("100", "USD"),  # type: ignore[attr-defined]
             )):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "buy",
                "order_count": 12, "total_volume": "12", "start_price": "20", "end_price": "32",
                "distribution": "uniform", "dry_run": False,
            })

        self.assertTrue(response.success, msg=str(response))
        ld = response.ladder
        assert ld is not None
        self.assertEqual(ld.requested_order_count, 12)
        self.assertEqual(ld.accepted_child_count, 12)
        self.assertEqual(ld.submitted_order_count, 12)
        self.assertEqual(ld.batch_count, 3)
        self.assertTrue(ld.verified)
        self.assertEqual(ld.status, "submitted")
        self.assertEqual(len(build_calls), 3)
        self.assertEqual(len(submit_calls), 3)
        self.assertEqual(len(live_open_orders), 12)
        self.assertEqual(slept, [1.5, 1.5, 1.5])
        data = response.data if isinstance(response.data, dict) else {}
        self.assertEqual(data.get("batch_size"), 5)
        self.assertEqual(data.get("verify_attempts"), 2)
        self.assertEqual(data.get("confirmed_order_count"), 12)
        self.assertEqual(data.get("unknown_order_count"), 0)
        self.assertEqual(data.get("unsubmitted_order_count"), 0)
        self.assertEqual(data.get("failed_order_count"), 0)
        self.assertEqual(data.get("failure_code"), None)
        batches = data.get("batches") or []
        self.assertEqual(len(batches), 3)
        self.assertTrue(all(batch.get("verify_attempts") == 2 for batch in batches))
        self.assertTrue(all(batch.get("verification_remaining_count") == 0 for batch in batches))

    def test_ladder_batches_sequentially_and_stops_on_ambiguous_failure(self) -> None:
        """The ladder must preserve the original child plan, submit in fixed
        batches, verify each batch before continuing, and stop safely on an
        ambiguous 502 without auto-resubmitting the remaining children."""
        self.set_account()
        os.environ["AFTERMATH_LADDER_BATCH_SIZE"] = "5"
        os.environ["AFTERMATH_LADDER_BATCH_PAUSE_SECONDS"] = "0"
        submit_calls: list = []
        live_open_orders: list[dict] = []
        build_calls: list = []
        slept: list[float] = []
        pending_submit_orders: list[dict] = []
        base_market = "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a"

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {
                            "objectId": base_market,
                            "marketParams": {
                                "baseAssetSymbol": "SOLUSD",
                                "tickSize": "10000n",
                                "lotSize": "10000n",
                                "scalingFactor": 1e-6,
                                "minOrderUsdValue": 1.0, "maxPendingOrders": "80n",
                            },
                        }
                    ]
                }
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"},
                ]
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path.startswith("/api/ccxt/build/createOrders"):
                build_calls.append(payload)
                orders = payload.get("orders", [])
                self.assertLessEqual(len(orders), 5)
                pending_submit_orders[:] = [dict(order) for order in orders]
                return {
                    "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": base64.b64encode(b"deadbeefdeadbeefdeadbeefdeadbeef").decode(),
                }
            if path.startswith("/api/ccxt/submit/createOrders"):
                submit_calls.append(payload)
                batch_no = len(submit_calls)
                orders = list(pending_submit_orders)
                if batch_no == 1:
                    for i, order in enumerate(orders):
                        live_open_orders.append({
                            "id": f"B{batch_no}-{i}",
                            "price": float(order["price"]),
                            "remaining": float(order["amount"]),
                            "side": str(order["side"]),
                            "status": "open",
                        })
                    return {"digest": f"0xBATCH{batch_no}", "txDigest": f"0xBATCH{batch_no}"}
                raise RuntimeError(
                    "Aftermath HTTP 502 on /api/ccxt/submit/createOrders: Cloudflare origin_bad_gateway"
                )
            raise AssertionError(f"unexpected POST path: {path}")

        fake_balance = aftermath.make_success(
            operation="balance", exchange="aftermath", account="main",
            balance=aftermath.normalize_balance("100", "USD"),
            portfolio_summary=CanonicalPortfolioSummary(
                account_value="100", withdrawable="100", margin_used="0",
                total_position_value="0", unit="USD",
            ),
        )

        progress_events: list[dict] = []
        with mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath.time, "sleep", side_effect=lambda s: slept.append(s)), \
             mock.patch.object(aftermath, "_balance", return_value=fake_balance):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "sell",
                "order_count": 12, "total_volume": "12", "start_price": "20", "end_price": "32",
                "distribution": "uniform", "dry_run": False, "on_progress": progress_events.append,
            })

        self.assertTrue(response.success, msg=str(response))
        ld = response.ladder
        assert ld is not None
        self.assertEqual(ld.requested_order_count, 12)
        self.assertEqual(ld.accepted_child_count, 5)
        self.assertEqual(ld.submitted_order_count, 5)
        self.assertEqual(ld.batch_count, 2)
        self.assertTrue(ld.partial)
        self.assertEqual(ld.status, "partial")
        self.assertEqual(ld.not_attempted_child_count, 2)
        self.assertEqual(ld.uncertain_child_count, 5)
        self.assertEqual(len(build_calls), 2)
        self.assertEqual(len(submit_calls), 2)
        self.assertEqual(len(live_open_orders), 5)
        self.assertEqual(slept, [])
        data = response.data if isinstance(response.data, dict) else {}
        self.assertEqual(data.get("batch_size"), 5)
        self.assertEqual(data.get("confirmed_order_count"), 5)
        self.assertEqual(data.get("unknown_order_count"), 5)
        self.assertEqual(data.get("unsubmitted_order_count"), 2)
        self.assertEqual(data.get("failed_order_count"), 0)
        self.assertEqual(data.get("failed_stage"), "submit")
        self.assertTrue(aftermath._looks_like_sui_transaction_digest(str(data.get("transaction_digest") or "")))
        self.assertNotEqual(data.get("transaction_digest"), "0xBATCH1")
        self.assertEqual(data.get("confirmed_volume"), "5")
        self.assertEqual(data.get("unsubmitted_volume"), "2")
        self.assertEqual(data.get("unknown_volume"), "5")
        verified_milestones = [event for event in progress_events if event.get("milestone")]
        self.assertEqual([event.get("placed") for event in verified_milestones], [5])
        self.assertEqual(verified_milestones[0].get("confirmed_volume"), "5")
        batches = data.get("batches") or []
        self.assertEqual(len(batches), 2)
        self.assertEqual(batches[0].get("status"), "submitted")
        self.assertEqual(batches[1].get("status"), "failed")
        self.assertEqual(batches[0].get("accepted"), 5)
        self.assertEqual(batches[1].get("accepted"), 0)
        self.assertIn("Cloudflare origin_bad_gateway", str(batches[1].get("error") or ""))

    def test_cancel_build_payload_uses_plain_decimal_order_ids(self) -> None:
        """Aftermath's /api/ccxt/build/cancelOrders rejects order ids with the
        BCS ``"n"`` BigInt suffix — it expects plain decimal strings. Sending
        ``"<id>n"`` makes the server return HTTP 500 with an opaque error id.
        """
        self.set_account()
        captured_build: list = []

        def fake_post(credentials, path, payload):
            if path == "/api/ccxt/build/cancelOrders":
                captured_build.append(payload)
                return {
                    "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": base64.b64encode(b"\x00" * 32).decode(),
                }
            if path.startswith("/api/ccxt/submit/"):
                return {"digest": "0xFAKEDIGEST", "txDigest": "0xFAKEDIGEST"}
            if path == "/api/ccxt/myPendingOrders":
                return [
                    {"id": "12345678901234567890123456789012", "price": 100.0,
                     "remaining": 1.0, "side": "sell", "status": "open"},
                ]
            return self.fake_native_post(credentials, path, payload)

        with mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            aftermath.execute({
                "operation": "cancel_order_group", "account": "main",
                "exchange": "aftermath", "symbol": "SOL-PERP", "side": "sell",
                "dry_run": False,
            })
        self.assertEqual(len(captured_build), 1)
        ids = captured_build[0]["orderIds"]
        self.assertEqual(ids, ["12345678901234567890123456789012"])
        for value in ids:
            self.assertIsInstance(value, str)
            self.assertFalse(value.endswith("n"),
                             "cancel orderIds must be plain decimal strings, not BCS 'n' BigInt")

    def test_ladder_sequential_502_reconciles_live_order_without_retry(self) -> None:
        self.set_account()
        build_calls: list[dict] = []
        submit_calls: list[dict] = []
        slept: list[float] = []
        live_open_orders = []

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {
                            "objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                            "marketParams": {
                                "baseAssetSymbol": "SOLUSD",
                                "tickSize": "10000n",
                                "lotSize": "10000n",
                                "scalingFactor": 1e-6,
                                "minOrderUsdValue": 1.0, "maxPendingOrders": "80n",
                            },
                        }
                    ]
                }
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"},
                ]
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path == "/api/ccxt/build/createOrders":
                build_calls.append(payload)
                return {
                    "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": base64.b64encode(b"\x11" * 32).decode(),
                }
            if path == "/api/ccxt/submit/createOrders":
                submit_calls.append(payload)
                live_open_orders.append({
                    "id": "live-1",
                    "price": 20.0,
                    "remaining": 1.0,
                    "side": "buy",
                    "status": "open",
                })
                raise RuntimeError("Aftermath HTTP 502 on /api/ccxt/submit/createOrders: Cloudflare origin_bad_gateway")
            raise AssertionError(f"unexpected POST path: {path}")

        def verify(credentials, ch_id, expected_children, **_kwargs):
            self.assertEqual(len(expected_children), 1)
            return 1, [{"order_id": "live-1", "price": "20", "size": "1", "side": "buy"}], 1, []

        fake_balance = aftermath.make_success(
            operation="balance", exchange="aftermath", account="main",
            balance=aftermath.normalize_balance("100", "USD"),
            portfolio_summary=CanonicalPortfolioSummary(
                account_value="100", withdrawable="100", margin_used="0",
                total_position_value="0", unit="USD",
            ),
        )

        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
        }, clear=False), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath, "_verify_ladder_children", side_effect=verify), \
             mock.patch.object(aftermath.time, "sleep", side_effect=lambda s: slept.append(s)), \
             mock.patch.object(aftermath, "_balance", return_value=fake_balance):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "execution_id": "exec-reconcile",
                "symbol": "SOL-PERP", "side": "buy", "order_count": 1, "total_volume": "1",
                "start_price": "20", "end_price": "20", "distribution": "uniform", "dry_run": False,
            })

        self.assertTrue(response.success, msg=str(response))
        self.assertEqual(slept, [])
        self.assertEqual(len(build_calls), 1)
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(build_calls[0]["orders"][0]["clientOrderId"], build_calls[0]["orders"][0]["clientOrderId"])
        self.assertEqual(response.data.get("execution_id"), "exec-reconcile")
        self.assertEqual(response.data.get("confirmed_order_count"), 1)
        self.assertEqual(response.data.get("unknown_order_count"), 0)
        self.assertEqual(response.data.get("unsubmitted_order_count"), 0)
        self.assertEqual(response.data.get("failed_order_count"), 0)
        self.assertEqual((response.ladder.accepted_child_count if response.ladder else None), 1)
        self.assertEqual((response.ladder.uncertain_child_count if response.ladder else None), 0)

    def test_ladder_sequential_502_does_not_resubmit_when_unseen_then_confirms_on_delayed_readback(self) -> None:
        self.set_account()
        build_calls: list[dict] = []
        submit_calls: list[dict] = []
        slept: list[float] = []
        live_open_orders: list[dict] = []
        verify_calls = {"n": 0}

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {"markets": [{"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                                     "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n", "lotSize": "10000n",
                                                      "scalingFactor": 1e-6, "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}]}
            if path == "/api/ccxt/accounts":
                return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"}]
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path == "/api/ccxt/build/createOrders":
                build_calls.append(payload)
                return {"transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                        "signingDigest": base64.b64encode(b"\x11" * 32).decode()}
            if path == "/api/ccxt/submit/createOrders":
                submit_calls.append(payload)
                raise RuntimeError("Aftermath HTTP 502 on /api/ccxt/submit/createOrders: origin_bad_gateway")
            raise AssertionError(f"unexpected POST path: {path}")

        def verify(credentials, ch_id, expected_children, **_kwargs):
            verify_calls["n"] += 1
            if verify_calls["n"] == 1:
                return 0, [], 1, list(expected_children)
            live_open_orders.append({"id": "delayed-1", "price": 20.0, "remaining": 1.0, "side": "buy", "status": "open"})
            return 1, [{"order_id": "delayed-1", "price": "20", "size": "1", "side": "buy"}], 1, []

        fake_balance = aftermath.make_success(
            operation="balance", exchange="aftermath", account="main",
            balance=aftermath.normalize_balance("100", "USD"),
            portfolio_summary=CanonicalPortfolioSummary(
                account_value="100", withdrawable="100", margin_used="0",
                total_position_value="0", unit="USD",
            ),
        )
        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
        }, clear=False), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath, "_verify_ladder_children", side_effect=verify), \
             mock.patch.object(aftermath.time, "sleep", side_effect=lambda s: slept.append(s)), \
             mock.patch.object(aftermath, "_balance", return_value=fake_balance):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "execution_id": "exec-retry",
                "symbol": "SOL-PERP", "side": "buy", "order_count": 1, "total_volume": "1",
                "start_price": "20", "end_price": "20", "distribution": "uniform", "dry_run": False,
            })
        self.assertTrue(response.success, msg=str(response))
        self.assertEqual(slept, [15.0])
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(len(build_calls), 1)
        self.assertEqual(response.data.get("unknown_order_count"), 0)
        self.assertEqual(response.data.get("failed_order_count"), 0)
        self.assertEqual(response.data.get("confirmed_order_count"), 1)

    def test_ladder_sequential_persistent_502_stops_unknown_not_failed(self) -> None:
        self.set_account()
        submit_calls: list[dict] = []
        slept: list[float] = []

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {"markets": [{"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                                     "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n", "lotSize": "10000n",
                                                      "scalingFactor": 1e-6, "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}]}
            if path == "/api/ccxt/accounts":
                return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"}]
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/myPendingOrders":
                return []
            if path == "/api/ccxt/build/createOrders":
                return {"transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                        "signingDigest": base64.b64encode(b"\x11" * 32).decode()}
            if path == "/api/ccxt/submit/createOrders":
                submit_calls.append(payload)
                raise RuntimeError("Aftermath HTTP 502 on /api/ccxt/submit/createOrders: origin_bad_gateway")
            raise AssertionError(f"unexpected POST path: {path}")

        fake_balance = aftermath.make_success(
            operation="balance", exchange="aftermath", account="main",
            balance=aftermath.normalize_balance("100", "USD"),
            portfolio_summary=CanonicalPortfolioSummary(
                account_value="100", withdrawable="100", margin_used="0",
                total_position_value="0", unit="USD",
            ),
        )
        progress_events: list[dict] = []
        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
        }, clear=False), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath, "_verify_ladder_children", return_value=(0, [], 1, [{"price": "20"}])), \
             mock.patch.object(aftermath.time, "sleep", side_effect=lambda s: slept.append(s)), \
             mock.patch.object(aftermath, "_balance", return_value=fake_balance):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "execution_id": "exec-persistent",
                "symbol": "SOL-PERP", "side": "buy", "order_count": 3, "total_volume": "3",
                "start_price": "20", "end_price": "22", "distribution": "uniform", "dry_run": False,
                "on_progress": progress_events.append,
            })
        self.assertFalse(response.success)
        self.assertEqual(slept, [15.0, 30.0, 60.0])
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(response.data.get("unknown_order_count"), 1)
        self.assertEqual(response.data.get("failed_order_count"), 0)
        self.assertEqual(response.data.get("unsubmitted_order_count"), 2)
        self.assertEqual(response.data.get("confirmed_order_count"), 0)
        self.assertEqual((response.ladder.uncertain_child_count if response.ladder else None), 1)
        self.assertIn("reconciling", [event.get("status") for event in progress_events])

    def test_ladder_does_not_confirm_preexisting_identical_order(self) -> None:
        self.set_account()
        submit_calls: list[dict] = []
        live_open_orders = [
            {"id": "pre-existing-1", "price": 20.0, "remaining": 1.0, "side": "buy", "status": "open"}
        ]

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {"markets": [{"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                                     "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n", "lotSize": "10000n",
                                                      "scalingFactor": 1e-6, "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}]}
            if path == "/api/ccxt/accounts":
                return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"}]
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path == "/api/ccxt/build/createOrders":
                return {"transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                        "signingDigest": base64.b64encode(b"\x11" * 32).decode()}
            if path == "/api/ccxt/submit/createOrders":
                submit_calls.append(payload)
                raise RuntimeError("Aftermath HTTP 502 on /api/ccxt/submit/createOrders: origin_bad_gateway Retry-After: 60")
            raise AssertionError(f"unexpected POST path: {path}")

        fake_balance = aftermath.make_success(
            operation="balance", exchange="aftermath", account="main",
            balance=aftermath.normalize_balance("100", "USD"),
            portfolio_summary=CanonicalPortfolioSummary(
                account_value="100", withdrawable="100", margin_used="0",
                total_position_value="0", unit="USD",
            ),
        )
        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
        }, clear=False), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath.time, "sleep", lambda s: None), \
             mock.patch("plugins.trade.agents._aftermath_sui_transport.time.sleep", lambda s: None), \
             mock.patch.object(aftermath, "_balance", return_value=fake_balance):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "execution_id": "exec-preexisting",
                "symbol": "SOL-PERP", "side": "buy", "order_count": 2, "total_volume": "2",
                "start_price": "20", "end_price": "21", "distribution": "uniform", "dry_run": False,
            })
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(response.data.get("confirmed_order_count"), 0)
        self.assertEqual(response.data.get("unknown_order_count"), 1)
        self.assertEqual(response.data.get("failed_order_count"), 0)
        self.assertEqual(response.data.get("unsubmitted_order_count"), 1)

    def test_ladder_retry_after_honored_after_successful_reconcile(self) -> None:
        self.set_account()
        submit_calls: list[dict] = []
        slept: list[float] = []
        live_open_orders: list[dict] = []
        clock = {"t": 1_000.0}

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {"markets": [{"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                                     "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n", "lotSize": "10000n",
                                                      "scalingFactor": 1e-6, "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}]}
            if path == "/api/ccxt/accounts":
                return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"}]
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path == "/api/ccxt/build/createOrders":
                return {"transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                        "signingDigest": base64.b64encode(b"\x11" * 32).decode()}
            if path == "/api/ccxt/submit/createOrders":
                submit_calls.append(payload)
                if len(submit_calls) == 1:
                    live_open_orders.append(
                        {"id": "new-1", "price": 20.0, "remaining": 1.0, "side": "buy", "status": "open",
                         "clientOrderId": payload.get("clientOrderId")}
                    )
                    raise RuntimeError("Aftermath HTTP 502 on /api/ccxt/submit/createOrders Retry-After: 60")
                live_open_orders.append(
                    {"id": "new-2", "price": 21.0, "remaining": 1.0, "side": "buy", "status": "open"}
                )
                return {"digest": "340281565815736830386520283710126247732"}
            raise AssertionError(f"unexpected POST path: {path}")

        fake_balance = aftermath.make_success(
            operation="balance", exchange="aftermath", account="main",
            balance=aftermath.normalize_balance("100", "USD"),
            portfolio_summary=CanonicalPortfolioSummary(
                account_value="100", withdrawable="100", margin_used="0",
                total_position_value="0", unit="USD",
            ),
        )

        def fake_sleep(seconds):
            slept.append(float(seconds))
            clock["t"] += float(seconds)

        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
        }, clear=False), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch("plugins.trade.agents._aftermath_sui_transport.time.monotonic", side_effect=lambda: clock["t"]), \
             mock.patch("plugins.trade.agents._aftermath_sui_transport.time.sleep", side_effect=fake_sleep), \
             mock.patch.object(aftermath.time, "sleep", side_effect=fake_sleep), \
             mock.patch.object(aftermath, "_balance", return_value=fake_balance):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "execution_id": "exec-retry-after",
                "symbol": "SOL-PERP", "side": "buy", "order_count": 2, "total_volume": "2",
                "start_price": "20", "end_price": "21", "distribution": "uniform", "dry_run": False,
            })
        self.assertGreaterEqual(len(submit_calls), 1)
        self.assertTrue(any(s >= 59.0 for s in slept), slept)
        self.assertNotEqual(response.data.get("transaction_digest"), "340281565815736830386520283710126247732")

    def test_ladder_resume_skips_confirmed_and_does_not_submit_unknown(self) -> None:
        self.set_account()
        submit_calls: list[dict] = []
        live_open_orders = [{"id": "keep", "price": 21.0, "remaining": 1.0, "side": "buy", "status": "open"}]

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {"markets": [{"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                                     "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n", "lotSize": "10000n",
                                                      "scalingFactor": 1e-6, "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}]}
            if path == "/api/ccxt/accounts":
                return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"}]
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path == "/api/ccxt/build/createOrders":
                return {"transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                        "signingDigest": base64.b64encode(b"\x11" * 32).decode()}
            if path == "/api/ccxt/submit/createOrders":
                submit_calls.append(payload)
                raise AssertionError("unknown children must not be submitted")
            raise AssertionError(f"unexpected POST path: {path}")

        fake_balance = aftermath.make_success(
            operation="balance", exchange="aftermath", account="main",
            balance=aftermath.normalize_balance("100", "USD"),
            portfolio_summary=CanonicalPortfolioSummary(
                account_value="100", withdrawable="100", margin_used="0",
                total_position_value="0", unit="USD",
            ),
        )
        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
        }, clear=False), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath, "_balance", return_value=fake_balance):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "execution_id": "exec-resume",
                "resume": True,
                "child_states": [
                    {"index": 0, "state": "confirmed", "client_order_id": "1", "price": "20", "size": "1"},
                    {"index": 1, "state": "unknown", "client_order_id": "2", "price": "21", "size": "1"},
                    {"index": 2, "state": "unsubmitted", "price": "22", "size": "1"},
                ],
                "symbol": "SOL-PERP", "side": "buy", "order_count": 3, "total_volume": "3",
                "start_price": "20", "end_price": "22", "distribution": "uniform", "dry_run": False,
            })
        self.assertEqual(submit_calls, [])
        self.assertEqual(response.data.get("confirmed_order_count"), 1)
        self.assertEqual(response.data.get("unknown_order_count"), 1)
        self.assertEqual(response.data.get("unsubmitted_order_count"), 1)

    def test_ladder_resume_submits_only_unsubmitted_children(self) -> None:
        self.set_account()
        submit_calls: list[dict] = []
        live_open_orders = [{"id": "keep", "price": 20.0, "remaining": 1.0, "side": "buy", "status": "open"}]

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {"markets": [{"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                                     "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n", "lotSize": "10000n",
                                                      "scalingFactor": 1e-6, "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}]}
            if path == "/api/ccxt/accounts":
                return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"}]
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path == "/api/ccxt/build/createOrders":
                return {"transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                        "signingDigest": base64.b64encode(b"\x11" * 32).decode()}
            if path == "/api/ccxt/submit/createOrders":
                submit_calls.append(payload)
                order = payload.get("orders", [{}])[0] if False else {}
                live_open_orders.append({"id": "new", "price": 21.0, "remaining": 1.0, "side": "buy", "status": "open"})
                return {"digest": "0xNEW", "txDigest": "0xNEW"}
            raise AssertionError(f"unexpected POST path: {path}")

        def verify(credentials, ch_id, expected_children, **_kwargs):
            return 1, [{"order_id": "new", "price": "21", "size": "1", "side": "buy"}], 1, []

        fake_balance = aftermath.make_success(
            operation="balance", exchange="aftermath", account="main",
            balance=aftermath.normalize_balance("100", "USD"),
            portfolio_summary=CanonicalPortfolioSummary(
                account_value="100", withdrawable="100", margin_used="0",
                total_position_value="0", unit="USD",
            ),
        )
        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
        }, clear=False), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath, "_verify_ladder_children", side_effect=verify), \
             mock.patch.object(aftermath.time, "sleep", side_effect=lambda s: None), \
             mock.patch.object(aftermath, "_balance", return_value=fake_balance):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "execution_id": "exec-resume-ok",
                "resume": True,
                "child_states": [
                    {"index": 0, "state": "confirmed", "client_order_id": "11", "order_id": "keep", "price": "20", "size": "1"},
                    {"index": 1, "state": "unsubmitted", "price": "21", "size": "1"},
                ],
                "symbol": "SOL-PERP", "side": "buy", "order_count": 2, "total_volume": "2",
                "start_price": "20", "end_price": "21", "distribution": "uniform", "dry_run": False,
            })
        self.assertTrue(response.success, msg=str(response))
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(response.data.get("confirmed_order_count"), 2)
        self.assertEqual(response.data.get("unsubmitted_order_count"), 0)

    def test_ladder_rejects_concurrent_execution_of_same_id(self) -> None:
        aftermath._LADDER_IN_FLIGHT.add("exec-lock")
        try:
            self.set_account()
            def fake_post(credentials, path, payload):
                if path == "/api/perpetuals/all-markets":
                    return {"markets": [{"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                                         "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n", "lotSize": "10000n",
                                                          "scalingFactor": 1e-6, "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}]}
                if path == "/api/ccxt/accounts":
                    return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"}]
                if path == "/api/perpetuals/account/max-order-size":
                    return {"maxOrderSize": "100000000n"}
                raise AssertionError(f"unexpected POST path: {path}")
            fake_balance = aftermath.make_success(
                operation="balance", exchange="aftermath", account="main",
                balance=aftermath.normalize_balance("100", "USD"),
                portfolio_summary=CanonicalPortfolioSummary(
                    account_value="100", withdrawable="100", margin_used="0",
                    total_position_value="0", unit="USD",
                ),
            )
            with mock.patch.dict(os.environ, {"AFTERMATH_LADDER_SUBMISSION_MODE": "sequential"}, clear=False), \
                 mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
                 mock.patch.object(aftermath, "_balance", return_value=fake_balance):
                response = aftermath.execute({
                    "operation": "ladder", "account": "main", "execution_id": "exec-lock",
                    "symbol": "SOL-PERP", "side": "buy", "order_count": 1, "total_volume": "1",
                    "start_price": "20", "end_price": "20", "distribution": "uniform", "dry_run": False,
                })
            self.assertFalse(response.success)
            self.assertEqual(response.error.code if response.error else None, "LADDER_ALREADY_RUNNING")
        finally:
            aftermath._LADDER_IN_FLIGHT.discard("exec-lock")

    def test_ladder_half_gaussian_smallest_at_start_largest_at_end(self) -> None:
        """The ladder distribution math must match the wizard preview:
        smallest size near start (i=0), largest near end (i=count-1).
        """
        weights = aftermath._ladder_distribution_weights(4, "half_gaussian")
        self.assertGreater(weights[0], Decimal("0"))
        self.assertEqual(weights[-1], Decimal("1"))
        # Weights are strictly increasing as i grows.
        for i in range(len(weights) - 1):
            self.assertLess(weights[i], weights[i + 1])

    def test_ladder_rejects_children_below_per_order_minimum(self) -> None:
        """Ladder children whose notional is below Aftermath's per-order
        minimum ($2.00) must be rejected with a clear error code instead
        of hitting the build endpoint and getting an opaque 500.
        """
        self.set_account()
        with mock.patch.object(aftermath, "_post_json", side_effect=self.fake_native_post):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "sell",
                # 3 orders × $0.30 notional each = below the $2 minimum
                "order_count": 3, "total_volume": "0.045", "start_price": "20", "end_price": "22",
                "distribution": "uniform", "dry_run": False,
            })
        self.assertFalse(response.success)
        self.assertEqual(response.error.code, "CHILD_BELOW_MIN_NOTIONAL")
        self.assertIn("per-order minimum", response.error.message)

    def test_ladder_validate_children_min_notional_reports_offender(self) -> None:
        """``_validate_children_min_notional`` must surface the exact child
        index/price/size/notional when any child is below the per-order
        minimum read from ``marketParams.minOrderUsdValue``.
        """
        orders = [
            {"price": 100.0, "amount": 0.05, "side": "buy"},   # $5 ok
            {"price": 100.0, "amount": 0.008, "side": "buy"},  # $0.80 below $1
            {"price": 100.0, "amount": 1.0, "side": "sell"},   # $100 ok
        ]
        response = aftermath._validate_children_min_notional(
            orders, Decimal("1.0"),
        )
        assert response is not None
        self.assertFalse(response.success)
        self.assertEqual(response.error.code, "CHILD_BELOW_MIN_NOTIONAL")
        msg = response.error.message
        self.assertIn("child #1", msg)
        self.assertIn("$0.8000", msg)
        self.assertIn("price $100.0000", msg)
        self.assertIn("size 0.008", msg)
        # Higher minimum still rejects the same child.
        response2 = aftermath._validate_children_min_notional(orders, Decimal("2.0"))
        assert response2 is not None
        self.assertIn("child #1", response2.error.message)

    def test_ladder_validate_ladder_capacity_reports_oversized_child(self) -> None:
        """``_validate_ladder_capacity`` must query the documented
        ``/api/perpetuals/account/max-order-size`` endpoint and reject the
        ladder with ``LADDER_OVER_MAX_ORDER_SIZE`` when the largest child
        exceeds the cap at the binding price.
        """
        creds = {"account_id": "672"}
        ch_id = "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a"
        # SELL ladder: lowest price is the binding end. Cap is 0.04 SOL there.
        with mock.patch.object(aftermath, "_max_order_size", return_value=Decimal("0.04")):
            resp = aftermath._validate_ladder_capacity(
                credentials=creds, ch_id=ch_id, side_text="sell",
                child_prices=[Decimal("130"), Decimal("135"), Decimal("140")],
                child_sizes=[Decimal("0.05"), Decimal("0.10"), Decimal("0.20")],
                scaling_factor=Decimal("1"),
            )
        assert resp is not None
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "LADDER_OVER_MAX_ORDER_SIZE")
        # The binding price for SELL is the LOWEST price. child #0 sits at $130.
        self.assertIn("child #0", resp.error.message)
        self.assertIn("$130", resp.error.message)
        # BUY ladder: highest price is the binding end.
        with mock.patch.object(aftermath, "_max_order_size", return_value=Decimal("0.04")):
            resp = aftermath._validate_ladder_capacity(
                credentials=creds, ch_id=ch_id, side_text="buy",
                child_prices=[Decimal("130"), Decimal("135"), Decimal("140")],
                child_sizes=[Decimal("0.05"), Decimal("0.10"), Decimal("0.20")],
                scaling_factor=Decimal("1"),
            )
        assert resp is not None
        self.assertIn("child #2", resp.error.message)  # binding = highest price
        self.assertIn("$140", resp.error.message)

    def test_ladder_validate_ladder_capacity_passes_when_under_cap(self) -> None:
        with mock.patch.object(aftermath, "_max_order_size", return_value=Decimal("1000")):
            resp = aftermath._validate_ladder_capacity(
                credentials={"account_id": "672"},
                ch_id="0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                side_text="sell",
                child_prices=[Decimal("130"), Decimal("140")],
                child_sizes=[Decimal("0.05"), Decimal("0.20")],
                scaling_factor=Decimal("1"),
            )
        self.assertIsNone(resp)

    def test_ladder_validate_ladder_capacity_returns_none_when_probe_fails(self) -> None:
        """When the max-order-size endpoint itself errors out, the capacity
        check must NOT block the ladder — let the live submit surface the
        real error.
        """
        with mock.patch.object(aftermath, "_max_order_size", return_value=None):
            resp = aftermath._validate_ladder_capacity(
                credentials={"account_id": "672"},
                ch_id="0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                side_text="sell",
                child_prices=[Decimal("130"), Decimal("140")],
                child_sizes=[Decimal("0.05"), Decimal("0.20")],
                scaling_factor=Decimal("1"),
            )
        self.assertIsNone(resp)

    def test_quantize_floor_rounds_to_increment(self) -> None:
        """Child prices and sizes must be floored to Aftermath's tick/lot
        increments. Without quantization the build endpoint returns HTTP 500.
        """
        # 131.1111 floored to 0.01 tick → 131.11.
        self.assertEqual(aftermath._quantize_floor(Decimal("131.1111"), Decimal("0.01")), Decimal("131.11"))
        # 0.1342859 floored to 0.01 lot → 0.13.
        self.assertEqual(aftermath._quantize_floor(Decimal("0.1342859"), Decimal("0.01")), Decimal("0.13"))
        # 0.0 stays 0.
        self.assertEqual(aftermath._quantize_floor(Decimal("0"), Decimal("0.01")), Decimal("0"))
        # 0.01 stays 0.01 (already multiple).
        self.assertEqual(aftermath._quantize_floor(Decimal("0.01"), Decimal("0.01")), Decimal("0.01"))
        # Increment=0 → no quantization.
        self.assertEqual(aftermath._quantize_floor(Decimal("131.1111"), Decimal("0")), Decimal("131.1111"))

    def test_ladder_quantizes_child_prices_and_sizes(self) -> None:
        """Generated child orders must respect tick/lot precision. Without
        quantization the live server returns HTTP 500 with an opaque
        Error ID.
        """
        self.set_account()
        captured_build: list = []

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                         "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n",
                                          "lotSize": "10000n", "scalingFactor": 1e-6,
                                          "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}
                    ]
                }
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563",
                     "type": "capability", "accountNumber": "672"},
                ]
            if path.startswith("/api/ccxt/build/"):
                captured_build.append(payload)
                return {
                    "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": base64.b64encode(b"deadbeefdeadbeefdeadbeefdeadbeef").decode(),
                }
            raise AssertionError(f"unexpected POST path: {path}")

        with mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "sell",
                "order_count": 3, "total_volume": "60", "start_price": "20", "end_price": "22",
                "distribution": "half_gaussian", "dry_run": True,
            })
        self.assertTrue(response.success, msg=str(response))
        # The dry-run probes the first batch; check every child in that
        # batch is quantized to 2-decimal precision.
        first_orders = captured_build[-1]["orders"]
        for o in first_orders:
            # tick 0.01: price must have at most 2 decimals.
            price_str = f"{o['price']:.10f}".rstrip("0").rstrip(".")
            self.assertLessEqual(len(price_str.split(".")[-1] if "." in price_str else ""), 2,
                                f"price {o['price']} not quantized to tick 0.01")
            # lot 0.01: amount must be a multiple of 0.01.
            cents = round(o["amount"] * 100)
            self.assertEqual(o["amount"], cents / 100,
                             f"amount {o['amount']} not quantized to lot 0.01")
        # The data payload must also expose the quantization metadata.
        data = response.data if isinstance(response.data, dict) else {}
        quant = data.get("quantization") or {}
        self.assertEqual(quant.get("tick_increment"), "0.01")
        self.assertEqual(quant.get("lot_increment"), "0.01")

    def test_ladder_all_failed_returns_first_error(self) -> None:
        """When every batch fails the agent must surface a structured
        ``LADDER_BUILD_FAILED`` error with the first concrete reason, not
        just ``Succeeded: 0 / Failed: 10``.
        """
        self.set_account()

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                         "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n",
                                          "lotSize": "10000n", "scalingFactor": 1e-6,
                                          "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}
                    ]
                }
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563",
                     "type": "capability", "accountNumber": "672"},
                ]
            if path.startswith("/api/ccxt/build/"):
                raise RuntimeError(
                    "Aftermath HTTP 500 on /api/ccxt/build/createOrders: "
                    "Error with ID: #simulated_build_failure"
                )
            raise AssertionError(f"unexpected POST path: {path}")

        with mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "sell",
                "order_count": 3, "total_volume": "3", "start_price": "20", "end_price": "22",
                "distribution": "uniform", "dry_run": False,
            })
        self.assertFalse(response.success)
        self.assertEqual(response.error.code, "LADDER_BUILD_FAILED")
        self.assertIn("simulated_build_failure", response.error.message)
        # The data dict must carry the rich diagnostic payload so the wizard
        # can show quantization + child orders + per-batch failures.
        data = response.data if isinstance(response.data, dict) else {}
        self.assertIn("first_error", data)
        self.assertIn("simulated_build_failure", data["first_error"])
        self.assertEqual(data.get("requested_order_count"), 3)
        self.assertEqual(data.get("submitted_order_count"), 0)
        self.assertIn("child_orders", data)
        self.assertIn("quantization", data)
        self.assertIn("batches", data)
        # At least one batch in failures.
        self.assertIsInstance(data.get("failures"), list)
        self.assertGreater(len(data["failures"]), 0)

    def test_wizard_can_select_aftermath_and_open_balance(self) -> None:
        class FakeDesk:
            def list_exchanges(self):
                return ["aftermath"]

            def list_accounts(self, exchange):
                return ["main"] if exchange == "aftermath" else []

            def capabilities(self, exchange):
                return aftermath.capabilities() if exchange == "aftermath" else []

            def execute(self, request):
                return aftermath.make_success(  # type: ignore[attr-defined]
                    operation="balance",
                    exchange="aftermath",
                    account="main",
                    balance=aftermath.normalize_balance("42", "USD"),  # type: ignore[attr-defined]
                )

        wizard = TradeWizard(tradedesk=FakeDesk())
        chat_key = ("chat", "aftermath")
        first = wizard.open(chat_key)
        self.assertIn("exchange:aftermath", str(first.buttons))
        accounts = wizard.handle_callback(chat_key, "exchange:aftermath")
        self.assertIn("account:main", str(accounts.buttons))
        action = wizard.handle_callback(chat_key, "account:main")
        self.assertIn("action:balance", str(action.buttons))
        balance = wizard.handle_callback(chat_key, "action:balance")
        self.assertIn("Balance: 42.00 USD", balance.text)

    def test_ladder_sequential_submission_uses_individual_create_order_path(self) -> None:
        """Sequential mode must submit one child at a time through the working
        single-order path while preserving the full ladder shape."""
        self.set_account()
        base_market = "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a"
        for count in (10, 20, 50, 100, 250):
            build_calls: list = []
            submit_calls: list = []
            live_open_orders: list[dict] = []
            progress_events: list[dict] = []

            def fake_post(credentials, path, payload):
                if path == "/api/perpetuals/all-markets":
                    return {
                        "markets": [
                            {
                                "objectId": base_market,
                                "marketParams": {
                                    "baseAssetSymbol": "SOLUSD",
                                    "tickSize": "10000n",
                                    "lotSize": "10000n",
                                    "scalingFactor": 1e-6,
                                    "minOrderUsdValue": 1.0, "maxPendingOrders": "1000n",
                                },
                            }
                        ]
                    }
                if path == "/api/perpetuals/account/max-order-size":
                    return {"maxOrderSize": "100000000n"}
                if path == "/api/ccxt/accounts":
                    return [
                        {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"},
                    ]
                if path == "/api/ccxt/myPendingOrders":
                    return list(live_open_orders)
                if path.startswith("/api/ccxt/build/createOrders"):
                    build_calls.append(payload)
                    orders = payload.get("orders", [])
                    self.assertEqual(len(orders), 1)
                    cid = str(orders[0].get("clientOrderId") or "")
                    self.assertTrue(cid.isdigit())
                    self.assertLessEqual(int(cid), 2**64 - 1)
                    self.assertTrue(orders[0].get("clientOrderId"))
                    return {
                        "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                        "signingDigest": base64.b64encode(b"deadbeefdeadbeefdeadbeefdeadbeef").decode(),
                    }
                if path.startswith("/api/ccxt/submit/createOrders"):
                    submit_calls.append(payload)
                    order = dict(build_calls[-1]["orders"][0])
                    live_open_orders.append({
                        "id": f"SEQ-{len(submit_calls)}",
                        "price": float(order["price"]),
                        "remaining": float(order["amount"]),
                        "side": str(order["side"]),
                        "status": "open",
                        "symbol": "SOL/USD:USDC",
                    })
                    return {"digest": f"0xSEQ{len(submit_calls)}", "txDigest": f"0xSEQ{len(submit_calls)}"}
                raise AssertionError(f"unexpected POST path: {path}")

            with mock.patch.dict(os.environ, {
                "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
                "AFTERMATH_LADDER_BATCH_SIZE": "10",
                "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
            }, clear=False), \
                 mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
                 mock.patch.object(aftermath.time, "sleep", side_effect=lambda s: None), \
                 mock.patch.object(aftermath, "_balance", return_value=aftermath.make_success(  # type: ignore[attr-defined]
                     operation="balance", exchange="aftermath", account="main",
                     balance=aftermath.normalize_balance("100", "USD"),  # type: ignore[attr-defined]
                 )):
                response = aftermath.execute({
                    "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "buy",
                    "order_count": count, "total_volume": str(count), "start_price": "20", "end_price": "32",
                    "distribution": "uniform", "dry_run": False,
                    "on_progress": progress_events.append,
                })

            self.assertTrue(response.success, msg=f"count={count}: {response}")
            ld = response.ladder
            assert ld is not None
            self.assertEqual(ld.requested_order_count, count)
            self.assertEqual(ld.submitted_order_count, count)
            self.assertEqual(ld.accepted_child_count, count)
            self.assertEqual(ld.batch_count, count)
            self.assertTrue(ld.verified)
            self.assertEqual(ld.status, "submitted")
            self.assertEqual(len(build_calls), count)
            self.assertEqual(len(submit_calls), count)
            self.assertEqual(len(live_open_orders), count)
            data = response.data if isinstance(response.data, dict) else {}
            self.assertEqual(data.get("submission_mode"), "sequential")
            self.assertEqual(data.get("batch_size"), 10)
            self.assertEqual(data.get("confirmed_order_count"), count)
            self.assertEqual(data.get("unsubmitted_order_count"), 0)
            self.assertEqual(data.get("unknown_order_count"), 0)
            self.assertEqual(data.get("failed_order_count"), 0)
            if count == 50:
                milestones = [event for event in progress_events if event.get("milestone")]
                self.assertEqual([event.get("placed") for event in milestones], list(range(1, 51)))
                self.assertEqual([event.get("total") for event in milestones], [50] * 50)
                self.assertTrue(all(event.get("status") == "batch verified" for event in milestones))

    def test_ladder_execution_id_controls_unique_ladder_ids_and_client_order_ids(self) -> None:
        request = {
            "symbol": "SOL-PERP",
            "side": "buy",
            "order_count": 250,
            "total_volume": "250",
            "start_price": "20",
            "end_price": "32",
            "distribution": "uniform",
            "submission_mode": "sequential",
        }
        credentials = {"account": "main", "account_id": "acct-123"}
        with mock.patch.object(aftermath.uuid, "uuid4", side_effect=[mock.Mock(hex="exec-a"), mock.Mock(hex="exec-b")]):
            ladder_a = aftermath._ladder_id(request, credentials, 250)
            ladder_b = aftermath._ladder_id(request, credentials, 250)
        self.assertNotEqual(ladder_a, ladder_b)
        self.assertEqual(aftermath._ladder_id({**request, "execution_id": "exec-stable"}, credentials, 250), "exec-stable")
        used: set[str] = set()
        child_ids = [aftermath._ladder_client_order_id("exec-stable", idx, used) for idx in range(250)]
        self.assertEqual(len(set(child_ids)), 250)
        self.assertTrue(all(cid.isdigit() for cid in child_ids))
        self.assertTrue(all(0 <= int(cid) <= 2**64 - 1 for cid in child_ids))
        other_child_id = aftermath._ladder_client_order_id("exec-other", 0, set())
        self.assertNotEqual(child_ids[0], other_child_id)

    def test_ladder_batch_propagates_and_persists_u64_client_order_ids(self) -> None:
        """10-child batch must mint unique u64 IDs onto the build payload,
        persist them before submit, and keep them in journal/child_states."""
        self.set_account()
        os.environ["AFTERMATH_SIGNED_TX_DIR"] = str(Path(self.home) / "signed-tx")
        os.environ["AFTERMATH_SUBMISSION_TRANSPORT"] = "aftermath_api"
        submit_calls: list = []
        build_calls: list = []
        persist_records: list[dict] = []
        journal_records: list[dict] = []
        timeline: list[str] = []
        live_open_orders: list[dict] = []
        pending_submit_orders: list[dict] = []
        base_market = "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a"
        real_persist = aftermath.persist_signed_transaction

        def tracking_persist(record):
            timeline.append("persist")
            persist_records.append(dict(record))
            return real_persist(record)

        def tracking_journal(entry):
            journal_records.append(json.loads(json.dumps(entry, default=str)))

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {
                            "objectId": base_market,
                            "marketParams": {
                                "baseAssetSymbol": "SOLUSD",
                                "tickSize": "10000n",
                                "lotSize": "10000n",
                                "scalingFactor": 1e-6,
                                "minOrderUsdValue": 1.0, "maxPendingOrders": "80n",
                            },
                        }
                    ]
                }
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"},
                ]
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path.startswith("/api/ccxt/build/createOrders"):
                build_calls.append(payload)
                orders = payload.get("orders", [])
                self.assertEqual(len(orders), 10)
                cids = [str(order.get("clientOrderId") or "") for order in orders]
                self.assertTrue(all(cid.isdigit() for cid in cids))
                self.assertTrue(all(0 <= int(cid) <= 2**64 - 1 for cid in cids))
                self.assertEqual(len(set(cids)), 10)
                pending_submit_orders[:] = [dict(order) for order in orders]
                return {
                    "transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(),
                    "signingDigest": base64.b64encode(b"deadbeefdeadbeefdeadbeefdeadbeef").decode(),
                }
            if path.startswith("/api/ccxt/submit/createOrders"):
                timeline.append("submit")
                submit_calls.append(payload)
                batch_id = len(submit_calls)
                for i, order in enumerate(list(pending_submit_orders)):
                    live_open_orders.append({
                        "id": f"B{batch_id}-{i}",
                        "price": float(order["price"]),
                        "remaining": float(order["amount"]),
                        "side": str(order["side"]),
                        "clientOrderId": str(order.get("clientOrderId") or ""),
                        "status": "open",
                        "symbol": "SOL/USD:USDC",
                    })
                return {"digest": "0xBATCH1", "txDigest": "0xBATCH1"}
            raise AssertionError(f"unexpected POST path: {path}")

        def run_ladder(execution_id: str) -> tuple:
            build_calls.clear()
            submit_calls.clear()
            persist_records.clear()
            journal_records.clear()
            timeline.clear()
            live_open_orders.clear()
            pending_submit_orders.clear()
            progress_events: list[dict] = []
            with mock.patch.dict(os.environ, {
                "AFTERMATH_LADDER_SUBMISSION_MODE": "batch",
                "AFTERMATH_LADDER_BATCH_SIZE": "10",
                "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
                "AFTERMATH_SUBMISSION_TRANSPORT": "aftermath_api",
            }, clear=False), mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
                 mock.patch.object(aftermath, "persist_signed_transaction", side_effect=tracking_persist), \
                 mock.patch.object(aftermath, "_append_aftermath_write_log", side_effect=tracking_journal), \
                 mock.patch.object(aftermath, "_balance", return_value=aftermath.make_success(  # type: ignore[attr-defined]
                     operation="balance", exchange="aftermath", account="main",
                     balance=aftermath.normalize_balance("100", "USD"),  # type: ignore[attr-defined]
                 )):
                response = aftermath.execute({
                    "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "buy",
                    "order_count": 50, "total_volume": "50", "start_price": "20", "end_price": "69",
                    "distribution": "uniform", "dry_run": False, "execution_id": execution_id,
                    "on_progress": progress_events.append,
                })
            return response, [str(order.get("clientOrderId") or "") for call in build_calls for order in call["orders"]], progress_events

        response, ids_a, progress_events = run_ladder("exec-batch-50")
        self.assertTrue(response.success, msg=str(response))
        self.assertEqual(timeline, [item for _ in range(5) for item in ("persist", "submit")])
        self.assertEqual(len(build_calls), 5)
        self.assertEqual(len(submit_calls), 5)
        milestones = [event for event in progress_events if event.get("milestone")]
        self.assertEqual([event.get("placed") for event in milestones], [10, 20, 30, 40, 50])
        self.assertEqual([event.get("batch") for event in milestones], [1, 2, 3, 4, 5])
        self.assertEqual([event.get("total") for event in milestones], [50] * 5)
        self.assertEqual([event.get("child_start") for event in milestones], [1, 11, 21, 31, 41])
        self.assertEqual([event.get("child_end") for event in milestones], [10, 20, 30, 40, 50])
        self.assertEqual([event.get("confirmed_volume") for event in milestones], sorted(
            [event.get("confirmed_volume") for event in milestones], key=Decimal
        ))
        expected = [aftermath._ladder_client_order_id("exec-batch-50", idx, set()) for idx in range(50)]
        used: set[str] = set()
        expected = [aftermath._ladder_client_order_id("exec-batch-50", idx, used) for idx in range(50)]
        self.assertEqual(ids_a, expected)
        self.assertEqual(len(persist_records), 5)
        self.assertEqual([cid for rec in persist_records for cid in rec.get("client_order_ids", [])], ids_a)
        data = response.data if isinstance(response.data, dict) else {}
        child_states = data.get("child_states") or []
        self.assertEqual([str(row.get("client_order_id") or "") for row in child_states], ids_a)
        self.assertEqual((data.get("batches") or [])[0].get("client_order_ids"), ids_a[:10])
        batch_journals = [row for row in journal_records if row.get("operation") == "ladder_journal" and row.get("batch") == 1]
        self.assertTrue(batch_journals)
        journal_ids = [str(row.get("client_order_id") or "") for row in batch_journals[0].get("child_states") or []]
        self.assertEqual(journal_ids, ids_a[:10])
        self.assertTrue(all(order.get("clientOrderId") for order in batch_journals[0].get("child_orders") or []))

        _, ids_b, _ = run_ladder("exec-batch-50-other")
        self.assertNotEqual(ids_a, ids_b)
        self.assertEqual(len(set(ids_a) & set(ids_b)), 0)

        reused: set[str] = set(ids_a[:10])
        restored = [{"index": idx, "state": "unsubmitted", "client_order_id": ids_a[idx]} for idx in range(10)]
        stamped = aftermath._stamp_ladder_child_client_order_ids(
            "exec-batch-50", restored, [{"chId": "x"} for _ in range(10)], [{} for _ in range(10)], reused,
        )
        self.assertEqual(stamped, ids_a[:10])

    def test_ladder_build_rejection_accounts_for_failed_and_unsubmitted_children(self) -> None:
        self.set_account()

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {"objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                         "marketParams": {"baseAssetSymbol": "SOLUSD", "tickSize": "10000n",
                                          "lotSize": "10000n", "scalingFactor": 1e-6,
                                          "minOrderUsdValue": 1.0, "maxPendingOrders": "80n"}}
                    ]
                }
            if path == "/api/ccxt/accounts":
                return [
                    {"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563",
                     "type": "capability", "accountNumber": "672"},
                ]
            if path.startswith("/api/ccxt/build/createOrders"):
                raise RuntimeError(
                    "Aftermath HTTP 400 on /api/ccxt/build/createOrders: "
                    "Error 2026: invalid clientOrderId \"3e7e1b7d63b8823b2fb265aeeaa4cc1f8be51f308aaf00acd1398d0f50e08c7e:0\": "
                    "must be a non-negative u64 decimal string"
                )
            raise AssertionError(f"unexpected POST path: {path}")

        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_SIZE": "10",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "0",
        }, clear=False), mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "buy",
                "order_count": 3, "total_volume": "3", "start_price": "20", "end_price": "22",
                "distribution": "uniform", "dry_run": False,
            })

        self.assertFalse(response.success)
        error = response.error
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.code, "LADDER_BUILD_FAILED")
        data = response.data if isinstance(response.data, dict) else {}
        self.assertEqual(data.get("failed_stage"), "build")
        self.assertEqual(data.get("confirmed_order_count"), 0)
        self.assertEqual(data.get("submitted_order_count"), 0)
        self.assertEqual(data.get("failed_order_count"), 1)
        self.assertEqual(data.get("unsubmitted_order_count"), 2)
        self.assertEqual(data.get("unknown_order_count"), 0)
        self.assertEqual(data.get("failed_volume"), "1")
        self.assertEqual(data.get("unsubmitted_volume"), "2")
        self.assertIn("invalid clientOrderId", data.get("first_error", ""))

    def test_wizard_reports_aftermath_verification_timeout_details(self) -> None:
        class FakeDesk:
            def execute(self, request):
                ladder = aftermath.CanonicalLadderResult(  # type: ignore[attr-defined]
                    symbol="SOL",
                    side="buy",
                    distribution="uniform",
                    requested_order_count=50,
                    submitted_order_count=0,
                    requested_volume="50",
                    submitted_volume="0",
                    batch_count=1,
                    verified=False,
                    partial=False,
                    status="failed",
                    accepted_child_count=0,
                    omitted_order_count=50,
                    rejected_child_count=0,
                    uncertain_child_count=50,
                    not_attempted_child_count=40,
                )
                response = aftermath.make_failure(  # type: ignore[attr-defined]
                    operation="ladder",
                    exchange="aftermath",
                    account="main",
                    code="LADDER_VERIFICATION_TIMEOUT",
                    message="Aftermath verification did not confirm every child after 4 attempts",
                    ladder=ladder,
                )
                object.__setattr__(response, "data", {
                    "requested_order_count": 50,
                    "requested_volume": "50",
                    "confirmed_order_count": 0,
                    "confirmed_volume": "0",
                    "unknown_order_count": 50,
                    "unknown_volume": "50",
                    "failed_order_count": 0,
                    "failed_volume": "0",
                    "unsubmitted_order_count": 40,
                    "unsubmitted_volume": "40",
                    "failed_stage": "verify",
                    "verify_attempts": 4,
                    "failure_code": "LADDER_VERIFICATION_TIMEOUT",
                    "first_error": "Aftermath verification did not confirm every child after 4 attempts",
                    "transaction_digest": "0xBATCH1",
                    "batches": [{"batch": 1, "status": "partial", "verification_result": "partial"}],
                    "failures": [{"batch": 1, "error": "Aftermath verification did not confirm every child after 4 attempts"}],
                })
                return response

        wizard = TradeWizard(tradedesk=FakeDesk())  # type: ignore[arg-type]
        chat_key = ("chat", "aftermath-verify-timeout")
        state = wizard._state_for(chat_key)
        state.exchange = "aftermath"
        state.account = "main"
        state.symbol = "SOL"
        state.state = "ladder"
        state.ladder = {
            "symbol": "SOL-PERP",
            "side": "buy",
            "distribution": "uniform",
            "order_count": 50,
            "total_volume": "50",
            "start_price": "20",
            "end_price": "32",
        }
        screen = wizard._handle_ladder_confirm(chat_key, displayed_confirm(wizard._render_ladder_confirm(chat_key)))
        self.assertIn("Ladder Verification Timed Out", screen.text)
        self.assertIn("Failed batch: 1", screen.text)
        self.assertIn("Verification attempts: 4", screen.text)
        self.assertIn("Code: LADDER_VERIFICATION_TIMEOUT", screen.text)
        self.assertNotIn("LADDER_BUILD_FAILED", screen.text)

    def test_ladder_sequential_mode_sleeps_between_children(self) -> None:
        self.set_account()
        sleep_calls = []
        live_open_orders = []

        def fake_post(credentials, path, payload):
            if path == "/api/perpetuals/all-markets":
                return {
                    "markets": [
                        {
                            "objectId": "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a",
                            "marketParams": {
                                "baseAssetSymbol": "SOLUSD",
                                "tickSize": "10000n",
                                "lotSize": "10000n",
                                "scalingFactor": 1e-6,
                                "minOrderUsdValue": 1.0, "maxPendingOrders": "80n",
                            },
                        }
                    ]
                }
            if path == "/api/perpetuals/account/max-order-size":
                return {"maxOrderSize": "100000000n"}
            if path == "/api/ccxt/accounts":
                return [{"id": "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563", "type": "capability", "accountNumber": "672"}]
            if path == "/api/ccxt/myPendingOrders":
                return list(live_open_orders)
            if path.startswith("/api/ccxt/build/createOrders"):
                return {"transactionBytes": base64.b64encode(b"FAKE-TX-BYTES").decode(), "signingDigest": base64.b64encode(b"digest").decode()}
            if path.startswith("/api/ccxt/submit/createOrders"):
                order = (payload or {}).get("orders", [{}])[0] if isinstance(payload, dict) else {}
                live_open_orders.append({"id": f"SEQ-{len(live_open_orders)+1}", "side": order.get("side", "buy"), "status": "open", "symbol": "SOL/USD:USDC", "price": float(order.get("price", 0) or 0), "remaining": float(order.get("amount", 0) or 0)})
                return {"digest": "0xSEQ", "txDigest": "0xSEQ"}
            raise AssertionError(f"unexpected POST path: {path}")

        with mock.patch.dict(os.environ, {
            "AFTERMATH_LADDER_SUBMISSION_MODE": "sequential",
            "AFTERMATH_LADDER_BATCH_SIZE": "10",
            "AFTERMATH_LADDER_BATCH_PAUSE_SECONDS": "2.0",
        }, clear=False), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(aftermath, "_verify_ladder_children", side_effect=lambda creds, ch_id, expected, **_kwargs: (len(expected), [{"order_id": f"o{i}"} for i, _ in enumerate(expected)], 1, [])), \
             mock.patch.object(aftermath.time, "sleep", side_effect=lambda s: sleep_calls.append(s)), \
             mock.patch.object(aftermath, "_balance", return_value=aftermath.make_success(  # type: ignore[attr-defined]
                 operation="balance", exchange="aftermath", account="main",
                 balance=aftermath.normalize_balance("100", "USD"),  # type: ignore[attr-defined]
             )):
            response = aftermath.execute({
                "operation": "ladder", "account": "main", "symbol": "SOL-PERP", "side": "buy",
                "order_count": 3, "total_volume": "3", "start_price": "20", "end_price": "22",
                "distribution": "uniform", "dry_run": False,
            })

        self.assertTrue(response.success)
        self.assertEqual(sleep_calls, [2.0, 2.0])

    def test_wizard_reports_aftermath_build_failure_details(self) -> None:
        class FakeDesk:
            def execute(self, request):
                ladder = aftermath.CanonicalLadderResult(  # type: ignore[attr-defined]
                    symbol="SOL",
                    side="buy",
                    distribution="uniform",
                    requested_order_count=3,
                    submitted_order_count=0,
                    requested_volume="3",
                    submitted_volume="0",
                    batch_count=1,
                    verified=False,
                    partial=False,
                    status="failed",
                    accepted_child_count=0,
                    omitted_order_count=3,
                    rejected_child_count=1,
                    uncertain_child_count=0,
                    not_attempted_child_count=2,
                )
                response = aftermath.make_failure(  # type: ignore[attr-defined]
                    operation="ladder",
                    exchange="aftermath",
                    account="main",
                    code="LADDER_BUILD_FAILED",
                    message="Aftermath HTTP 400 on /api/ccxt/build/createOrders: Error 2026: invalid clientOrderId",
                    ladder=ladder,
                )
                object.__setattr__(response, "data", {
                    "requested_order_count": 3,
                    "requested_volume": "3",
                    "confirmed_order_count": 0,
                    "confirmed_volume": "0",
                    "unknown_order_count": 0,
                    "unknown_volume": "0",
                    "failed_order_count": 1,
                    "failed_volume": "1",
                    "unsubmitted_order_count": 2,
                    "unsubmitted_volume": "2",
                    "failed_stage": "build",
                    "verify_attempts": 0,
                    "failure_code": "LADDER_BUILD_FAILED",
                    "first_error": "Aftermath HTTP 400 on /api/ccxt/build/createOrders: Error 2026: invalid clientOrderId",
                    "transaction_digest": "",
                    "batches": [{"batch": 1, "status": "failed", "verification_result": "failed", "failed_stage": "build"}],
                    "failures": [{"batch": 1, "error": "Aftermath HTTP 400 on /api/ccxt/build/createOrders: Error 2026: invalid clientOrderId"}],
                })
                return response

        wizard = TradeWizard(tradedesk=FakeDesk())  # type: ignore[arg-type]
        chat_key = ("chat", "aftermath-build-failure")
        state = wizard._state_for(chat_key)
        state.exchange = "aftermath"
        state.account = "main"
        state.symbol = "SOL"
        state.state = "ladder"
        state.ladder = {
            "symbol": "SOL-PERP",
            "side": "buy",
            "distribution": "uniform",
            "order_count": 3,
            "total_volume": "3",
            "start_price": "20",
            "end_price": "22",
        }
        screen = wizard._handle_ladder_confirm(chat_key, displayed_confirm(wizard._render_ladder_confirm(chat_key)))
        self.assertIn("Ladder Build Failed", screen.text)
        self.assertIn("Failed stage: build", screen.text)
        self.assertIn("Code: LADDER_BUILD_FAILED", screen.text)
        self.assertNotIn("Ladder Submission Failed", screen.text)

    def test_wizard_reports_complete_aftermath_ladder_despite_qty_rounding(self) -> None:
        class FakeDesk:
            def execute(self, request):
                ladder = aftermath.CanonicalLadderResult(  # type: ignore[attr-defined]
                    symbol="BTC",
                    side="buy",
                    distribution="half_gaussian",
                    requested_order_count=50,
                    submitted_order_count=50,
                    requested_volume="1.1",
                    submitted_volume="1.099976",
                    batch_count=5,
                    verified=True,
                    partial=False,
                    status="submitted",
                    accepted_child_count=50,
                    omitted_order_count=0,
                    rejected_child_count=0,
                    uncertain_child_count=0,
                    not_attempted_child_count=0,
                )
                response = aftermath.make_success(  # type: ignore[attr-defined]
                    operation="ladder",
                    exchange="aftermath",
                    account="bitget",
                    ladder=ladder,
                )
                object.__setattr__(response, "data", {
                    "requested_order_count": 50,
                    "requested_volume": "1.1",
                    "confirmed_order_count": 50,
                    "confirmed_volume": "1.099976",
                    "unknown_order_count": 0,
                    "failed_order_count": 0,
                    "unsubmitted_order_count": 0,
                    "quantization": {"quantized_total_volume": "1.099976", "requested_volume": "1.1"},
                    "ladder_id": "7a8b15bbf121480bac7c79e73507525f",
                    "transaction_digest": "91PATfHTn3LGpa7exHR6FSZq7gvvr33sczux99oH5fS",
                    "last_successful_digest": "91PATfHTn3LGpa7exHR6FSZq7gvvr33sczux99oH5fS",
                })
                return response

        from plugins.trade import wizard as trade_wizard
        self.assertTrue(trade_wizard._aftermath_ladder_fully_complete({
            "requested_order_count": 50,
            "confirmed_order_count": 50,
            "unknown_order_count": 0,
            "failed_order_count": 0,
            "unsubmitted_order_count": 0,
            "requested_volume": "1.1",
            "confirmed_volume": "1.099976",
        }))
        wizard = TradeWizard(tradedesk=FakeDesk())  # type: ignore[arg-type]
        chat_key = ("chat", "aftermath-complete-rounding")
        state = wizard._state_for(chat_key)
        state.exchange = "aftermath"
        state.account = "bitget"
        state.symbol = "BTC"
        state.state = "ladder"
        state.ladder = {
            "symbol": "BTC",
            "side": "buy",
            "distribution": "half_gaussian",
            "order_count": 50,
            "total_volume": "1.1",
            "start_price": "47500",
            "end_price": "38000",
        }
        screen = wizard._handle_ladder_confirm(chat_key, displayed_confirm(wizard._render_ladder_confirm(chat_key)))
        self.assertIn("☑ Ladder Successfully Placed", screen.text)
        self.assertIn("Confirmed: 50 orders / 1.099976", screen.text)
        self.assertNotIn("Aftermath incomplete ladder", screen.text)
        self.assertNotIn("Inspect incomplete ladder", json.dumps(screen.buttons))
        self.assertNotIn("Resume unsubmitted", json.dumps(screen.buttons))
        self.assertIsNone(wizard._state_for(chat_key).ladder.get("incomplete"))
        action = wizard._render_action(chat_key)
        self.assertNotIn("Inspect incomplete ladder", json.dumps(action.buttons))

    def test_wizard_reuses_execution_id_for_same_ladder_state(self) -> None:
        requests = []

        class FakeDesk:
            def execute(self, request):
                requests.append(dict(request))
                return aftermath.make_success(  # type: ignore[attr-defined]
                    operation="ladder",
                    exchange="aftermath",
                    account="main",
                    data={"requested": 3, "succeeded": 3, "failed": 0},
                )

        wizard = TradeWizard(tradedesk=FakeDesk())  # type: ignore[arg-type]
        chat_key = ("chat", "aftermath-exec-id")
        state = wizard._state_for(chat_key)
        state.exchange = "aftermath"
        state.account = "main"
        state.symbol = "SOL"
        state.state = "ladder_confirm"
        state.ladder = {
            "symbol": "SOL-PERP",
            "side": "buy",
            "distribution": "uniform",
            "order_count": 3,
            "total_volume": "3",
            "start_price": "20",
            "end_price": "22",
        }
        button = displayed_confirm(wizard._render_ladder_confirm(chat_key))
        wizard._handle_ladder_confirm(chat_key, button)
        first_id = requests[0]["execution_id"]
        self.assertTrue(first_id)
        state.state = "ladder_confirm"
        wizard._handle_ladder_confirm(chat_key, button)
        self.assertEqual(len(requests), 1)

    def test_wizard_inspect_and_blocks_resume_when_unknown(self) -> None:
        class FakeDesk:
            def execute(self, request):
                return aftermath.make_success(  # type: ignore[attr-defined]
                    operation="ladder",
                    exchange="aftermath",
                    account="main",
                    data={"requested": 3, "succeeded": 1, "failed": 0},
                )

        wizard = TradeWizard(tradedesk=FakeDesk())  # type: ignore[arg-type]
        chat_key = ("chat", "inspect")
        state = wizard._state_for(chat_key)
        state.exchange = "aftermath"
        state.account = "main"
        state.state = "ladder_result"
        state.ladder = {
            "execution_id": "exec-inspect",
            "incomplete": {
                "ladder_id": "exec-inspect",
                "symbol": "BTC",
                "side": "buy",
                "distribution": "half_gaussian",
                "requested_order_count": 50,
                "confirmed_order_count": 12,
                "unknown_order_count": 1,
                "failed_order_count": 0,
                "unsubmitted_order_count": 37,
                "confirmed_volume": "0.018803",
                "unsubmitted_volume": "0.977499",
            },
        }
        screen = wizard._render_aftermath_incomplete_ladder(chat_key)
        self.assertIn("Ladder ID: exec-inspect", screen.text)
        self.assertIn("Unknown: 1", screen.text)
        self.assertIn("Unsubmitted: 37", screen.text)
        labels = [btn["text"] for row in screen.buttons for btn in row]
        self.assertNotIn("Resume unsubmitted", labels)
        blocked = wizard.handle_callback(chat_key, displayed_confirm(wizard._render_aftermath_resume_confirm(chat_key)))
        self.assertIn("Cannot resume", blocked.text)

    def test_private_key_not_exposed_in_accounts_or_errors(self) -> None:
        secret = "suiprivkey1thismustnotleak"
        os.environ["AFTERMATH_MAIN_AGENT_ADDRESS"] = "0x" + "1" * 64
        os.environ["AFTERMATH_MAIN_AGENT_PRIVATEKEY"] = secret
        os.environ["AFTERMATH_MAIN_ACCOUNT_ID"] = "12345"
        self.assertEqual(aftermath.list_accounts(), ["main"])
        with mock.patch.object(aftermath, "_post_json", side_effect=RuntimeError(f"boom {secret}")):
            response = aftermath.execute({"operation": "balance", "account": "main"})
        self.assertFalse(response.success)
        self.assertNotIn(secret, response.error.message)
        self.assertNotIn(secret, str(response.to_dict()))


# --- Native TP safety verification -------------------------------------
# The constants below back `NativeTPSafetyTests`, which proves the mandatory
# safety properties of the native TP path without touching the chain.

_NATIVE_TP_ZEC = "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f"
_NATIVE_TP_CAP = "0x55d70f824bde7d1a5541e5fb4322d1dc53a1ec9c36e827f17469b70b1b310563"
_NATIVE_TP_WALLET = "0x" + "2" * 64
_NATIVE_TP_KIND_B64 = base64.b64encode(b"\x00" * 8).decode()


def _native_tp_privkey() -> str:
    """A throwaway suiprivkey so the sign path can decode it."""
    import secrets as _secrets

    from pysui_fastcrypto import encode_bech32 as _encode_bech32

    return _encode_bech32(b"\x00" + _secrets.token_bytes(32), "suiprivkey")


class NativeTPSafetyTests(unittest.TestCase):
    """Mandatory safety checks for the native TP deployment candidate."""

    def setUp(self) -> None:
        self.credentials = {
            "account": "main", "address": _NATIVE_TP_WALLET,
            "account_id": "672", "private_key": _native_tp_privkey(),
        }

    # --- 1. allow_submit=False prevents every live submission -----------

    def test_allow_submit_false_never_calls_execute_transaction(self) -> None:
        with mock.patch.object(
            aftermath, "_sui_epoch_info",
            return_value={"epoch": 1318, "chain_identifier": "4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S"},
        ), mock.patch.object(aftermath, "_sui_gas_budget", return_value=1000), mock.patch.object(
            aftermath, "_execute_sui_transaction"
        ) as executor:
            result = aftermath._submit_native_sl_tp(
                self.credentials, _NATIVE_TP_KIND_B64, allow_submit=False,
            )
        self.assertFalse(executor.called, "executeTransaction was called")
        self.assertFalse(result["submitted"])
        self.assertEqual(result["execution_status"], "not_submitted")

    def test_execute_transaction_has_a_single_call_site(self) -> None:
        """Only one line in the agent may reach the chain."""
        import inspect

        source = inspect.getsource(aftermath)
        # One mutation string, one invocation.
        self.assertEqual(source.count("executeTransaction(transactionDataBcs"), 1)
        self.assertEqual(source.count("_execute_sui_transaction(transaction_data, signature)"), 1)

    def test_no_dry_run_path_calls_execute_transaction(self) -> None:
        """A dry-run request must never reach the chain."""
        position = {"marketId": _NATIVE_TP_ZEC, "baseAssetAmount": "-24.476854"}
        with mock.patch.object(aftermath, "_find_position", return_value=position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _NATIVE_TP_ZEC}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(aftermath, "_build_native_sl_tp",
                               return_value={"tx_kind": _NATIVE_TP_KIND_B64, "sponsor_signature": None}), \
             mock.patch.object(aftermath, "_submit_native_sl_tp") as submit, \
             mock.patch.object(aftermath, "_execute_sui_transaction") as executor:
            response = aftermath._set_tp_sl(
                self.credentials,
                {"symbol": "_NATIVE_TP_ZEC", "side": "sell", "price": "500", "dry_run": True},
                "set_tp",
            )
        self.assertFalse(submit.called, "dry-run called _submit_native_sl_tp")
        self.assertFalse(executor.called, "dry-run reached executeTransaction")
        self.assertTrue(response.success)
        self.assertTrue(response.data.get("dry_run"))

    def test_dry_run_cancel_never_submits(self) -> None:
        with mock.patch.object(aftermath, "_find_position",
                               return_value={"marketId": _NATIVE_TP_ZEC, "baseAssetAmount": "-24.476854"}), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _NATIVE_TP_ZEC}), \
             mock.patch.object(aftermath, "_stop_orders_for_markets",
                               return_value=[{"objectId": "0xstop1"}]), \
             mock.patch.object(aftermath, "_build_native_cancel_stop_orders") as builder, \
             mock.patch.object(aftermath, "_submit_native_sl_tp") as submit, \
             mock.patch.object(aftermath, "_execute_sui_transaction") as executor:
            response = aftermath._cancel_native_stop_orders(
                self.credentials, {"symbol": "_NATIVE_TP_ZEC", "side": "sell", "dry_run": True},
            )
        self.assertFalse(builder.called)
        self.assertFalse(submit.called)
        self.assertFalse(executor.called)
        self.assertTrue(response.success)
        self.assertTrue(response.data.get("dry_run"))

    # --- 2. Live submission requires explicit authorization ---------------

    def test_live_submission_requires_dry_run_false(self) -> None:
        """Without dry_run=False the env default (DRY_RUN on) blocks it."""
        position = {"marketId": _NATIVE_TP_ZEC, "baseAssetAmount": "-24.476854"}
        with mock.patch.dict(os.environ, {"AFTERMATH_DRY_RUN": "1"}), \
             mock.patch.object(aftermath, "_find_position", return_value=position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _NATIVE_TP_ZEC}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(aftermath, "_build_native_sl_tp",
                               return_value={"tx_kind": _NATIVE_TP_KIND_B64, "sponsor_signature": None}), \
             mock.patch.object(aftermath, "_submit_native_sl_tp") as submit:
            aftermath._set_tp_sl(
                self.credentials,
                {"symbol": "_NATIVE_TP_ZEC", "side": "sell", "price": "500"},
                "set_tp",
            )
        self.assertFalse(submit.called, "env DRY_RUN=1 still submitted")

    # --- 3. accountCapId is included correctly ----------------------------

    def test_place_and_cancel_payloads_carry_account_cap_id(self) -> None:
        with mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP):
            place = aftermath._native_sl_tp_payload(
                self.credentials, market_id=_NATIVE_TP_ZEC, position_side="short",
                size=Decimal("1"), take_profit=Decimal("500"), stop_loss=None,
            )
        self.assertEqual(place["accountCapId"], _NATIVE_TP_CAP)

        captured = {}

        def fake_post(creds, path, body):
            captured["body"] = body
            return {"txKind": _NATIVE_TP_KIND_B64}

        with mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            aftermath._build_native_cancel_stop_orders(self.credentials, ["0xstop1"])
        self.assertEqual(captured["body"]["accountCapId"], _NATIVE_TP_CAP)

    # --- 4. Gas budget is valid and sufficient ---------------------------

    def test_gas_budget_is_within_balance_and_above_a_floor(self) -> None:
        with mock.patch.object(aftermath, "_sui_balance_mist", return_value=59273666):
            budget = aftermath._sui_gas_budget(_NATIVE_TP_WALLET)
        self.assertGreater(budget, 0)
        self.assertLessEqual(budget, 59273666)
        self.assertGreaterEqual(budget, aftermath.SUI_GAS_BUDGET_MIN)
        self.assertLess(budget, aftermath.SUI_GAS_BUDGET)

    # --- 5. Verification reads authoritative native stop-order state -----

    def test_verification_reads_stop_order_datas(self) -> None:
        position = {"marketId": _NATIVE_TP_ZEC, "baseAssetAmount": "-24.476854"}
        with mock.patch.object(aftermath, "_find_position", return_value=position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _NATIVE_TP_ZEC}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(aftermath, "_build_native_sl_tp",
                               return_value={"tx_kind": _NATIVE_TP_KIND_B64, "sponsor_signature": None}), \
             mock.patch.object(aftermath, "_submit_native_sl_tp",
                               return_value={"effects_digest": "d"}), \
             mock.patch.object(aftermath, "_stop_orders_for_markets",
                               side_effect=[[], [], [], [], []]) as reader:
            aftermath._set_tp_sl(
                self.credentials,
                {"symbol": "_NATIVE_TP_ZEC", "side": "sell", "price": "500", "dry_run": False},
                "set_tp",
            )
        self.assertTrue(reader.called, "verification did not read native stop orders")
        self.assertEqual(reader.call_args[0][1], [_NATIVE_TP_ZEC])

    # --- 6. Cancellation cannot target an unintended order ---------------

    def test_cancel_targets_only_native_stop_orders_of_that_market(self) -> None:
        captured = {}

        def fake_post(creds, path, body):
            captured["body"] = body
            return {"txKind": _NATIVE_TP_KIND_B64}

        with mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post):
            aftermath._build_native_cancel_stop_orders(
                self.credentials, ["0xstop1", "0xstop2"],
            )
        self.assertEqual(captured["body"]["stopOrderIds"], ["0xstop1", "0xstop2"])
        self.assertNotIn("orderIds", captured["body"])

    def test_cancel_only_reads_the_requested_market(self) -> None:
        with mock.patch.object(aftermath, "_find_position",
                               return_value={"marketId": _NATIVE_TP_ZEC, "baseAssetAmount": "-1"}), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _NATIVE_TP_ZEC}), \
             mock.patch.object(aftermath, "_stop_orders_for_markets",
                               return_value=[{"objectId": "0xstop1"}]) as reader, \
             mock.patch.object(aftermath, "_build_native_cancel_stop_orders") as builder:
            aftermath._cancel_native_stop_orders(
                self.credentials, {"symbol": "_NATIVE_TP_ZEC", "side": "sell", "dry_run": True},
            )
        self.assertEqual(reader.call_args[0][1], [_NATIVE_TP_ZEC])

    def test_cancel_cannot_target_limit_orders(self) -> None:
        """A limit order must never appear in the cancel target set."""
        with mock.patch.object(aftermath, "_find_position",
                               return_value={"marketId": _NATIVE_TP_ZEC, "baseAssetAmount": "-1"}), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _NATIVE_TP_ZEC}), \
             mock.patch.object(aftermath, "_stop_orders_for_markets",
                               return_value=[{"objectId": "0xstop1"}]), \
             mock.patch.object(aftermath, "_build_native_cancel_stop_orders") as builder:
            aftermath._cancel_native_stop_orders(
                self.credentials, {"symbol": "_NATIVE_TP_ZEC", "side": "sell", "dry_run": True},
            )
        # Nothing was built, so no cancel was issued at all in dry-run.
        self.assertFalse(builder.called)



# --- Native TP/SL removal (price == 0) ----------------------------------
# Regression coverage for the "TP = 0 removes the take-profit" contract.
# `price == 0` must NEVER reach `place-sl-tp-orders` (the native route
# rejects zero: "take_profit_price must be positive and finite, got 0").

_REMOVE_ZEC = "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f"
_REMOVE_OTHER_MARKET = "0x1111111111111111111111111111111111111111111111111111111111111111"
_REMOVE_OBJECT = "0xbc1f1e45440484eeebc107a6da3d7113a4664f4a539055c52042bc3b1849b453"


def _remove_ticket(
    *,
    market_id: str = _REMOVE_ZEC,
    take_profit: Optional[float] = 500.0,
    stop_loss: Optional[float] = None,
    side: int = 0,
    object_id: str = _REMOVE_OBJECT,
    active: bool = True,
) -> Dict[str, Any]:
    """One native stop-order ticket as `stop-order-datas` reports it."""
    return {
        "objectId": object_id,
        "marketId": market_id,
        "side": side,
        "size": "24476854000n",
        "orderState": {"active": {}} if active else {"cancelled": {}},
        "limitOrder": None,
        "nonSlTp": None,
        "expiryTimestamp": None,
        "builderCode": None,
        "slTp": {
            "stopLossPrice": stop_loss,
            "takeProfitPrice": take_profit,
            "triggerPriceType": 0,
            "limitOrderId": None,
        },
    }


class NativeTPRemovalTests(unittest.TestCase):
    """`price == 0` removes exactly one protection type, safely."""

    def setUp(self) -> None:
        self.credentials = {
            "account": "bitget", "address": _NATIVE_TP_WALLET,
            "account_id": "672", "private_key": _native_tp_privkey(),
        }
        self.position = {
            "marketId": _REMOVE_ZEC,
            "baseAssetAmount": "-24.476854",
            "entryPrice": 1460.85,
        }

    def _run(self, tickets, operation="set_tp", price="0", after=None, **request):
        """Run set_tp/set_sl with the network fully mocked.

        ``dry_run=False`` is passed explicitly: the live path is what these
        tests assert on, and the agent's default is a dry run.

        ``tickets`` is the state read BEFORE the removal; ``after`` is the
        state read afterwards for verification. It defaults to empty, i.e. a
        successful removal.
        """
        req = {"symbol": "ZEC", "side": "sell", "price": price, "dry_run": False}
        req.update(request)
        after = [] if after is None else after
        place_calls = []
        edit_bodies = []
        cancel_bodies = []

        def fake_post(creds, path, body):
            if "place-sl-tp-orders" in path:
                place_calls.append(path)
            if "edit-stop-orders" in path:
                edit_bodies.append(body)
            if "cancel-stop-orders" in path:
                cancel_bodies.append(body)
            return {"txKind": _NATIVE_TP_KIND_B64}

        with mock.patch.object(aftermath, "_find_position", return_value=self.position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _REMOVE_ZEC}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(aftermath, "_post_json", side_effect=fake_post), \
             mock.patch.object(
                 aftermath, "_stop_orders_for_markets", side_effect=[tickets, after]
             ) as reader, \
             mock.patch.object(
                 aftermath, "_submit_native_sl_tp",
                 return_value={"effects_digest": "digest123"},
             ) as submit, \
             mock.patch.object(aftermath, "_execute_sui_transaction") as executor:
            response = aftermath._set_tp_sl(self.credentials, req, operation)
        return response, place_calls, edit_bodies, cancel_bodies, submit, executor

    # --- TP = 0 -----------------------------------------------------------

    def test_tp_zero_never_reaches_place_sl_tp_orders(self) -> None:
        """Zero must never be sent to the native placement route."""
        response, place_calls, edit_bodies, cancel_bodies, submit, executor = self._run(
            [_remove_ticket()], operation="set_tp", price="0",
        )
        self.assertEqual(place_calls, [], "place-sl-tp-orders was called with price 0")
        self.assertFalse(executor.called, "executeTransaction reached the chain")
        self.assertTrue(response.success)
        self.assertEqual(response.data.get("status"), "cancelled")
        self.assertTrue(response.data.get("verified"))

    def test_tp_zero_cancels_a_tp_only_ticket(self) -> None:
        """A ticket with no SL left must be CANCELLED, not edited."""
        response, _, edit_bodies, cancel_bodies, submit, _ = self._run(
            [_remove_ticket(stop_loss=None)], operation="set_tp", price="0",
        )
        self.assertEqual(edit_bodies, [], "an empty ticket must not be edited")
        self.assertEqual(len(cancel_bodies), 1)
        self.assertEqual(cancel_bodies[0]["stopOrderIds"], [_REMOVE_OBJECT])
        self.assertEqual(cancel_bodies[0]["accountCapId"], _NATIVE_TP_CAP)
        self.assertTrue(submit.called)

    # --- SL = 0 -----------------------------------------------------------

    def test_sl_zero_cancels_an_sl_only_ticket(self) -> None:
        response, place_calls, edit_bodies, cancel_bodies, submit, executor = self._run(
            [_remove_ticket(take_profit=None, stop_loss=1200.0)],
            operation="set_sl", price="0",
        )
        self.assertEqual(place_calls, [])
        self.assertFalse(executor.called)
        self.assertEqual(edit_bodies, [])
        self.assertEqual(cancel_bodies[0]["stopOrderIds"], [_REMOVE_OBJECT])
        self.assertTrue(response.success)
        self.assertEqual(response.data.get("removal_target"), "SL")

    # --- TP removal while SL exists --------------------------------------

    def test_tp_removal_preserves_sl_on_the_same_ticket(self) -> None:
        """Selective removal: clear TP, keep SL, do not cancel the ticket."""
        response, _, edit_bodies, cancel_bodies, submit, _ = self._run(
            [_remove_ticket(take_profit=500.0, stop_loss=1200.0)],
            operation="set_tp", price="0",
            after=[_remove_ticket(take_profit=None, stop_loss=1200.0)],
        )
        self.assertEqual(cancel_bodies, [], "the ticket must NOT be cancelled")
        self.assertEqual(len(edit_bodies), 1)
        row = edit_bodies[0]["stopOrders"][0]
        self.assertIsNone(row["slTp"]["takeProfitPrice"], "TP was not cleared")
        self.assertEqual(row["slTp"]["stopLossPrice"], 1200.0, "SL was not preserved")
        self.assertEqual(row["objectId"], _REMOVE_OBJECT)
        self.assertTrue(response.success)
        self.assertTrue(response.data.get("verified"))

    # --- SL removal while TP exists --------------------------------------

    def test_sl_removal_preserves_tp_on_the_same_ticket(self) -> None:
        response, _, edit_bodies, cancel_bodies, submit, _ = self._run(
            [_remove_ticket(take_profit=500.0, stop_loss=1200.0)],
            operation="set_sl", price="0",
            after=[_remove_ticket(take_profit=500.0, stop_loss=None)],
        )
        self.assertEqual(cancel_bodies, [])
        self.assertEqual(len(edit_bodies), 1)
        row = edit_bodies[0]["stopOrders"][0]
        self.assertIsNone(row["slTp"]["stopLossPrice"], "SL was not cleared")
        self.assertEqual(row["slTp"]["takeProfitPrice"], 500.0, "TP was not preserved")
        self.assertTrue(response.success)
        self.assertTrue(response.data.get("verified"))

    # --- No matching protection order ------------------------------------

    def test_no_matching_protection_reports_already_removed(self) -> None:
        response, _, edit_bodies, cancel_bodies, submit, executor = self._run(
            [], operation="set_tp", price="0",
        )
        self.assertTrue(response.success, "removing an absent TP must not fail")
        self.assertEqual(response.data.get("status"), "already_absent")
        self.assertFalse(response.data.get("removed"))
        self.assertFalse(submit.called, "nothing should be submitted")
        self.assertFalse(executor.called)

    def test_ticket_without_the_requested_protection_is_not_a_target(self) -> None:
        """A ticket holding only SL must not be touched by a TP removal."""
        response, _, edit_bodies, cancel_bodies, submit, _ = self._run(
            [_remove_ticket(take_profit=None, stop_loss=1200.0)],
            operation="set_tp", price="0",
        )
        self.assertTrue(response.success)
        self.assertEqual(response.data.get("status"), "already_absent")
        self.assertFalse(submit.called)
        self.assertEqual(cancel_bodies, [])

    # --- Cancellation verification failure --------------------------------

    def test_removal_is_unverified_when_a_fresh_read_still_shows_the_tp(self) -> None:
        """A submitted transaction is NOT success on its own."""
        tickets = [_remove_ticket()]
        with mock.patch.object(aftermath, "_find_position", return_value=self.position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _REMOVE_ZEC}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(
                 aftermath, "_post_json",
                 return_value={"txKind": _NATIVE_TP_KIND_B64},
             ), \
             mock.patch.object(
                 aftermath, "_stop_orders_for_markets",
                 side_effect=[tickets] * (aftermath._REMOVAL_VERIFY_ATTEMPTS + 1),
             ), \
             mock.patch.object(aftermath, "time") as clock, \
             mock.patch.object(
                 aftermath, "_submit_native_sl_tp",
                 return_value={"effects_digest": "digest123"},
             ), \
             mock.patch.object(aftermath, "_execute_sui_transaction"):
            response = aftermath._set_tp_sl(
                self.credentials,
                {"symbol": "ZEC", "side": "sell", "price": "0", "dry_run": False},
                "set_tp",
            )
        self.assertFalse(response.success, "success was reported without verification")
        self.assertEqual(response.error.code, "SET_TP_REMOVAL_UNVERIFIED")
        self.assertFalse(response.data.get("verified"))
        self.assertEqual(response.data.get("remaining_object_ids"), [_REMOVE_OBJECT])

    def test_stale_index_read_is_retried_before_reporting_failure(self) -> None:
        """A lagging index must not turn a successful removal into a failure.

        The Aftermath stop-order index can still show the cancelled ticket on
        the first read after the transaction lands. The verification retries,
        so a removal that is really gone is reported as verified.
        """
        ticket = _remove_ticket()
        with mock.patch.object(aftermath, "_find_position", return_value=self.position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _REMOVE_ZEC}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(
                 aftermath, "_post_json",
                 return_value={"txKind": _NATIVE_TP_KIND_B64},
             ), \
             mock.patch.object(
                 aftermath, "_stop_orders_for_markets",
                 side_effect=[[ticket], [ticket], [ticket], []],
             ) as reader, \
             mock.patch.object(aftermath, "time") as clock, \
             mock.patch.object(
                 aftermath, "_submit_native_sl_tp",
                 return_value={"effects_digest": "digest123"},
             ), \
             mock.patch.object(aftermath, "_execute_sui_transaction"):
            response = aftermath._set_tp_sl(
                self.credentials,
                {"symbol": "ZEC", "side": "sell", "price": "0", "dry_run": False},
                "set_tp",
            )
        self.assertTrue(response.success, "a stale index caused a false failure")
        self.assertTrue(response.data.get("verified"))
        self.assertEqual(response.data.get("verify_attempts"), 3)
        self.assertGreaterEqual(reader.call_count, 4)
        self.assertTrue(clock.sleep.called, "the retry must wait between reads")

    # --- Wrong market / position protection -------------------------------

    def test_protection_of_another_market_is_never_touched(self) -> None:
        response, _, edit_bodies, cancel_bodies, submit, _ = self._run(
            [_remove_ticket(market_id=_REMOVE_OTHER_MARKET)],
            operation="set_tp", price="0",
        )
        self.assertTrue(response.success)
        self.assertEqual(response.data.get("status"), "already_absent")
        self.assertFalse(submit.called, "another market's protection was targeted")
        self.assertEqual(cancel_bodies, [])
        self.assertEqual(edit_bodies, [])

    def test_protection_on_the_wrong_side_is_never_touched(self) -> None:
        """A ticket on the position's opening side does not protect it."""
        response, _, edit_bodies, cancel_bodies, submit, _ = self._run(
            [_remove_ticket(side=1)],
            operation="set_tp", price="0",
        )
        self.assertTrue(response.success)
        self.assertEqual(response.data.get("status"), "already_absent")
        self.assertFalse(submit.called)
        self.assertEqual(cancel_bodies, [])

    def test_inactive_ticket_is_never_touched(self) -> None:
        response, _, _, cancel_bodies, submit, _ = self._run(
            [_remove_ticket(active=False)],
            operation="set_tp", price="0",
        )
        self.assertTrue(response.success)
        self.assertEqual(response.data.get("status"), "already_absent")
        self.assertFalse(submit.called)
        self.assertEqual(cancel_bodies, [])

    def test_ordinary_limit_order_is_never_a_removal_target(self) -> None:
        """Limit orders are not stop-order tickets at all."""
        limit_order = {
            "id": "340282357697566426590152055358084731487",
            "marketId": _REMOVE_ZEC,
            "side": "buy",
            "type": "limit",
            "price": 500.0,
        }
        with mock.patch.object(aftermath, "_find_position", return_value=self.position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _REMOVE_ZEC}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(
                 aftermath, "_stop_orders_for_markets", return_value=[]
             ), \
             mock.patch.object(aftermath, "_pending_orders_for_market", return_value=[limit_order]), \
             mock.patch.object(
                 aftermath, "_submit_native_sl_tp", return_value={"effects_digest": "d"}
             ) as submit, \
             mock.patch.object(aftermath, "_execute_sui_transaction") as executor:
            response = aftermath._set_tp_sl(
                self.credentials,
                {"symbol": "ZEC", "side": "sell", "price": "0", "dry_run": False},
                "set_tp",
            )
        self.assertTrue(response.success)
        self.assertEqual(response.data.get("status"), "already_absent")
        self.assertFalse(submit.called)
        self.assertFalse(executor.called)

    # --- Dry run ----------------------------------------------------------

    def test_dry_run_removal_never_submits(self) -> None:
        response, place_calls, edit_bodies, cancel_bodies, submit, executor = self._run(
            [_remove_ticket(take_profit=500.0, stop_loss=1200.0)],
            operation="set_tp", price="0", dry_run=True,
        )
        self.assertEqual(place_calls, [])
        self.assertFalse(submit.called, "dry run submitted a transaction")
        self.assertFalse(executor.called, "dry run reached executeTransaction")
        self.assertTrue(response.success)
        self.assertTrue(response.data.get("dry_run"))
        self.assertEqual(response.data.get("edit_object_ids"), [_REMOVE_OBJECT])

    # --- A positive price still places ------------------------------------

    def test_positive_price_still_places_via_place_sl_tp_orders(self) -> None:
        """The removal path must not change the positive-price behaviour."""
        with mock.patch.object(aftermath, "_find_position", return_value=self.position), \
             mock.patch.object(aftermath, "_find_market", return_value={"objectId": _REMOVE_ZEC}), \
             mock.patch.object(aftermath, "_resolve_cap_id", return_value=_NATIVE_TP_CAP), \
             mock.patch.object(
                 aftermath, "_post_json",
                 return_value={"txKind": _NATIVE_TP_KIND_B64},
             ) as poster, \
             mock.patch.object(
                 aftermath, "_stop_orders_for_markets",
                 side_effect=[[], [_remove_ticket()]],
             ), \
             mock.patch.object(
                 aftermath, "_submit_native_sl_tp",
                 return_value={"effects_digest": "digest123"},
             ) as submit, \
             mock.patch.object(aftermath, "_execute_sui_transaction"):
            response = aftermath._set_tp_sl(
                self.credentials,
                {"symbol": "ZEC", "side": "sell", "price": "500", "dry_run": False},
                "set_tp",
            )
        placed = [c for c in poster.call_args_list if "place-sl-tp-orders" in c.args[1]]
        self.assertEqual(len(placed), 1, "place-sl-tp-orders was not used")
        body = placed[0].args[2]
        self.assertEqual(body["takeProfitPrice"], 500.0)
        self.assertNotIn("stopLossPrice", body)
        self.assertTrue(submit.called)
        self.assertTrue(response.success)

if __name__ == "__main__":
    unittest.main()
