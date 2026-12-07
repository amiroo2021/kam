from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from plugins.trade.agents import x_azverse_agent as azverse


def _btc_row(**extra):
    row = {
        "symbol": "btc_usdt",
        "baseCoin": "btc",
        "quoteCoin": "usdt",
        "tradeSwitch": True,
        "isOpenApi": True,
        "contractType": "PERPETUAL",
        "pricePrecision": 1,
        "quantityPrecision": 4,
        "minQty": "0.0001",
        "minNotional": "0.5",
        "minStepPrice": "0.1",
        "maxOpenOrders": 200,
        "maxEntrusts": 100,
    }
    row.update(extra)
    return row


class AzverseHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.mkdtemp()
        env_patch = mock.patch.dict(
            os.environ,
            {"AZVERSE_WRITE_ENABLED": "", "AZVERSE_DRY_RUN": "1", "HERMES_HOME": self.home},
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        azverse._LADDER_IN_FLIGHT.clear()
        azverse._LIMITER._halt_until = 0.0
        azverse._LIMITER._asset.clear()
        azverse._LIMITER._ip.clear()
        azverse._LIMITER._user.clear()
        self._recon_attempts = mock.patch.object(azverse, "_AZVERSE_RECONCILE_ATTEMPTS", 2)
        self._recon_delay = mock.patch.object(azverse, "_AZVERSE_RECONCILE_DELAY_S", 0)
        self._seq_pause = mock.patch.object(azverse, "_AZVERSE_SEQUENTIAL_PAUSE_S", 0)
        self._recon_attempts.start()
        self._recon_delay.start()
        self._seq_pause.start()
        self.addCleanup(self._recon_attempts.stop)
        self.addCleanup(self._recon_delay.stop)
        self.addCleanup(self._seq_pause.stop)

    def _live(self):
        return mock.patch.dict(os.environ, {"AZVERSE_WRITE_ENABLED": "1", "AZVERSE_DRY_RUN": "0"}, clear=False)

    def _creds(self):
        return {"account": "amiroo", "api_key": "key", "secret": "secret", "api_base": azverse.DEFAULT_API_BASE}

    def test_batch_size_unpublished_default_and_ceiling(self) -> None:
        self.assertEqual(azverse._create_batch_size(), 20)
        with mock.patch.dict(os.environ, {"AZVERSE_CREATE_BATCH_SIZE": "50"}):
            self.assertEqual(azverse._create_batch_size(), 50)
        with mock.patch.dict(os.environ, {"AZVERSE_CREATE_BATCH_SIZE": "999"}):
            self.assertEqual(azverse._create_batch_size(), 100)

    def test_dry_run_btc_half_gaussian_100(self) -> None:
        posted = []
        with mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_signed_request", side_effect=lambda *a, **k: posted.append((a, k)) or {}):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "half_gaussian",
                    "order_count": "100",
                    "total_volume": "1",
                    "start_price": "46500",
                    "end_price": "38000",
                    "dry_run": True,
                }
            )
        self.assertTrue(response.success, response)
        self.assertEqual(response.ladder.status, "dry_run")
        children = response.data["children"]
        self.assertEqual(len(children), 100)
        sizes = [float(c["origQty"]) for c in children]
        self.assertLessEqual(sizes[0], sizes[-1])
        self.assertEqual(posted, [])

    def test_max_open_orders_is_per_market_not_account(self) -> None:
        zec_opens = [{"symbol": "zec_usdt", "orderId": str(i), "orderSide": "SELL"} for i in range(98)]
        posted = []
        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", return_value=zec_opens), mock.patch.object(
            azverse, "_signed_request", side_effect=lambda *a, **k: posted.append((a, k)) or {
                "createOrdersResponse": []
            }
        ):
            code = azverse._preflight_ladder(
                self._creds(),
                native="btc_usdt",
                instrument=azverse._instrument_dict(_btc_row()),
                children=[{"origQty": "0.01"}] * 100,
            )
        self.assertIsNone(code)

    def test_oversized_ladder_rejected_before_post(self) -> None:
        posted = []
        opens = [{"symbol": "btc_usdt", "orderId": str(i)} for i in range(150)]
        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", return_value=opens), mock.patch.object(
            azverse, "_signed_request", side_effect=lambda *a, **k: posted.append((a, k)) or {}
        ):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": "60",
                    "total_volume": "6",
                    "start_price": "100",
                    "end_price": "90",
                }
            )
        self.assertFalse(response.success)
        self.assertEqual(response.error.code, "MAX_OPEN_ORDERS")
        self.assertEqual(posted, [])

    def test_batch_chunking_100_children(self) -> None:
        calls = []

        def fake(_creds, method, path, query=None, body=None):
            calls.append(path)
            if path == azverse.ORDER_CREATE_BATCH_PATH:
                raw = json.loads(body["list"])
                return {
                    "createOrdersResponse": [
                        {"clientOrderId": item["clientOrderId"], "orderId": f"o{i}", "createState": 1}
                        for i, item in enumerate(raw)
                    ]
                }
            return {"items": [], "total": 0}

        with self._live(), mock.patch.dict(os.environ, {"AZVERSE_CREATE_BATCH_SIZE": "20"}), mock.patch.object(
            azverse, "_lookup_credentials", return_value=self._creds()
        ), mock.patch.object(azverse, "_symbol_rows", return_value=[_btc_row()]), mock.patch.object(
            azverse, "_fetch_open_orders", return_value=[]
        ), mock.patch.object(azverse, "_signed_request", side_effect=fake):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": "100",
                    "total_volume": "1",
                    "start_price": "46500",
                    "end_price": "38000",
                }
            )
        self.assertTrue(response.success, getattr(response, "error", None))
        self.assertEqual(calls.count(azverse.ORDER_CREATE_BATCH_PATH), 5)
        self.assertEqual(response.ladder.accepted_child_count, 100)

    def test_ambiguous_true_result_reconciles_and_does_not_sequential(self) -> None:
        calls = []

        opens = [
            {"symbol": "btc_usdt", "orderId": "x1", "state": "PLACED", "orderSide": "BUY", "price": "100", "origQty": "0.01", "clientOrderId": None},
            {"symbol": "btc_usdt", "orderId": "x2", "state": "PLACED", "orderSide": "BUY", "price": "90", "origQty": "0.01", "clientOrderId": None},
        ]

        def fake(_creds, method, path, query=None, body=None):
            calls.append(path)
            if path == azverse.ORDER_CREATE_BATCH_PATH:
                return True
            if path == azverse.ORDER_HISTORY_PATH:
                return {"hasNext": False, "items": []}
            if path == azverse.ORDERS_PATH:
                return {"page": 1, "ps": 20, "total": 2, "items": None}
            raise AssertionError(path)

        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", return_value=opens), mock.patch.object(
            azverse, "_signed_request", side_effect=fake
        ):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": "2",
                    "total_volume": "0.02",
                    "start_price": "100",
                    "end_price": "90",
                }
            )
        self.assertNotIn(azverse.ORDER_CREATE_PATH, calls)
        self.assertTrue(response.success)
        self.assertEqual(response.ladder.accepted_child_count, 2)

    def test_timeout_does_not_retry_create(self) -> None:
        calls = []

        def fake(_creds, method, path, query=None, body=None):
            calls.append(path)
            if path == azverse.ORDER_CREATE_BATCH_PATH:
                raise RuntimeError("timed out")
            return {"items": [], "total": 0}

        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", return_value=[]), mock.patch.object(
            azverse, "_signed_request", side_effect=fake
        ):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": "2",
                    "total_volume": "0.02",
                    "start_price": "100",
                    "end_price": "90",
                }
            )
        self.assertEqual(calls.count(azverse.ORDER_CREATE_BATCH_PATH), 1)
        self.assertEqual(response.error.code, "ORDER_STATUS_UNKNOWN")

    def test_duplicate_confirm_rejected(self) -> None:
        fp = azverse._ladder_fingerprint(
            {
                "account": "amiroo",
                "symbol": "btc_usdt",
                "side": "buy",
                "distribution": "uniform",
                "order_count": "2",
                "total_volume": "0.02",
                "start_price": "100",
                "end_price": "90",
            }
        )
        self.assertTrue(azverse._claim_ladder(fp))
        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", return_value=[]):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": "2",
                    "total_volume": "0.02",
                    "start_price": "100",
                    "end_price": "90",
                }
            )
        self.assertEqual(response.error.code, "DUPLICATE_LADDER")

    def test_rate_limit_429_marks_unknown_no_sequential(self) -> None:
        calls = []

        def fake(_creds, method, path, query=None, body=None):
            calls.append(path)
            raise azverse.AzverseRateLimitError("AZverse HTTP 429", retry_after=1, locked=False)

        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", return_value=[]), mock.patch.object(
            azverse, "_signed_request", side_effect=fake
        ):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": "2",
                    "total_volume": "0.02",
                    "start_price": "100",
                    "end_price": "90",
                }
            )
        self.assertNotIn(azverse.ORDER_CREATE_PATH, calls)
        self.assertEqual(response.error.code, "ORDER_STATUS_UNKNOWN")

    def test_account_lock_halts_writes(self) -> None:
        azverse._LIMITER.halt_writes(30)
        self.assertTrue(azverse._LIMITER.writes_halted())
        with self.assertRaises(azverse.AzverseWriteHalt):
            azverse._LIMITER.acquire(azverse.ORDER_CREATE_PATH, "amiroo", is_write=True)

    def test_market_order_dry_run_omits_price(self) -> None:
        posted = []
        with mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_signed_request", side_effect=lambda *a, **k: posted.append((a, k)) or {}):
            response = azverse.execute(
                {
                    "operation": "new_order",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "order_type": "market",
                    "volume": "0.01",
                }
            )
        self.assertTrue(response.success)
        self.assertEqual(response.order.order_type, "market")
        self.assertEqual(posted, [])

    def test_simulated_ladders_rejected_over_capacity(self) -> None:
        for n in (1, 2, 10, 20, 50, 100, 200, 250):
            opens = [{"symbol": "btc_usdt", "orderId": "1"}] * 0
            cap = 200
            children = [{}] * n
            code = None
            if n > cap:
                with mock.patch.object(azverse, "_find_symbol_row", return_value=_btc_row()), mock.patch.object(
                    azverse, "_open_count_for_market", return_value=0
                ):
                    code = azverse._preflight_ladder(
                        self._creds(),
                        native="btc_usdt",
                        instrument=azverse._instrument_dict(_btc_row()),
                        children=[{"origQty": "0.001"}] * n,
                    )
                self.assertEqual(code, "MAX_OPEN_ORDERS", n)
            else:
                with mock.patch.object(azverse, "_find_symbol_row", return_value=_btc_row()), mock.patch.object(
                    azverse, "_open_count_for_market", return_value=0
                ):
                    code = azverse._preflight_ladder(
                        self._creds(),
                        native="btc_usdt",
                        instrument=azverse._instrument_dict(_btc_row()),
                        children=[{"origQty": "0.001"}] * n,
                    )
                self.assertIsNone(code, n)

    def test_extract_none_items_is_empty(self) -> None:
        rows = azverse._extract_order_rows({"page": 1, "ps": 20, "total": 0, "items": None})
        self.assertEqual(rows, [])

    def test_match_ignores_null_client_id_and_uses_price_qty(self) -> None:
        chunk = [{"clientOrderId": "azabc", "symbol": "btc_usdt", "orderSide": "BUY", "price": "46300", "origQty": "0.0002"}]
        rows = [{"symbol": "btc_usdt", "orderId": "555", "state": "PLACED", "orderSide": "BUY", "price": "46300.0", "origQty": "0.0002", "clientOrderId": None}]
        reports = azverse._match_chunk_to_rows(chunk, rows, "btc_usdt")
        self.assertEqual(reports[0]["status"], "accepted")
        self.assertEqual(reports[0]["order_id"], "555")

    def test_batch_true_empty_book_falls_back_to_sequential_create(self) -> None:
        calls = []

        def fake(_creds, method, path, query=None, body=None):
            calls.append(path)
            if path == azverse.ORDER_CREATE_BATCH_PATH:
                return True
            if path == azverse.ORDER_CREATE_PATH:
                return {"orderId": f"seq-{len(calls)}"}
            if path == azverse.ORDER_HISTORY_PATH:
                return {"hasNext": False, "items": []}
            return {"page": 1, "ps": 20, "total": 0, "items": None}

        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", return_value=[]), mock.patch.object(
            azverse, "_signed_request", side_effect=fake
        ):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": "2",
                    "total_volume": "0.02",
                    "start_price": "100",
                    "end_price": "90",
                }
            )
        self.assertTrue(response.success, getattr(response, "error", None))
        self.assertEqual(calls.count(azverse.ORDER_CREATE_BATCH_PATH), 1)
        self.assertEqual(calls.count(azverse.ORDER_CREATE_PATH), 2)
        self.assertEqual(response.ladder.accepted_child_count, 2)

    def test_delayed_visibility_does_not_sequential(self) -> None:
        calls = []

        def fetch(_creds):
            if calls.count(azverse.ORDER_CREATE_BATCH_PATH) == 0:
                return []
            return [
                {"symbol": "btc_usdt", "orderId": "d1", "state": "PLACED", "orderSide": "BUY", "price": "100", "origQty": "0.01", "clientOrderId": None},
                {"symbol": "btc_usdt", "orderId": "d2", "state": "PLACED", "orderSide": "BUY", "price": "90", "origQty": "0.01", "clientOrderId": None},
            ]

        def fake(_creds, method, path, query=None, body=None):
            calls.append(path)
            if path == azverse.ORDER_CREATE_BATCH_PATH:
                return True
            if path == azverse.ORDER_HISTORY_PATH:
                return {"hasNext": False, "items": []}
            if path == azverse.ORDER_CREATE_PATH:
                raise AssertionError("sequential not allowed")
            return {"items": None}

        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", side_effect=fetch), mock.patch.object(
            azverse, "_signed_request", side_effect=fake
        ):
            response = azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": "2",
                    "total_volume": "0.02",
                    "start_price": "100",
                    "end_price": "90",
                }
            )
        self.assertTrue(response.success)
        self.assertNotIn(azverse.ORDER_CREATE_PATH, calls)
        self.assertEqual(response.ladder.child_order_ids, ["d1", "d2"])


class AzverseWizardMarketTests(unittest.TestCase):
    def test_azverse_offers_market_type_then_skips_price(self) -> None:
        from plugins.trade.wizard import TradeWizard

        desk = mock.Mock()
        desk.capabilities.return_value = ["new_order", "market_order"]
        desk.list_exchanges.return_value = ["azverse"]
        desk.list_accounts.return_value = ["amiroo"]
        wizard = TradeWizard(tradedesk=desk)
        key = ("az",)
        state = wizard._state_for(key)
        state.exchange = "azverse"
        state.account = "amiroo"
        state.symbol = "BTC"
        state.order["symbol"] = "BTC"
        screen = wizard._handle_new_order_side(key, "side:buy")
        self.assertEqual(screen.state, "new_order_type")
        self.assertTrue(any("Market" in (b.get("text") or "") for row in screen.buttons for b in row))
        screen = wizard._handle_new_order_type(key, "otype:market")
        self.assertEqual(screen.state, "awaiting_volume")
        state.state = "awaiting_volume"
        screen = wizard._handle_new_order_text(key, "0.01")
        self.assertEqual(screen.state, "new_order_confirm")
        self.assertIn("Price: Market", screen.text)
        desk.execute.return_value = mock.Mock(success=True, order=mock.Mock(status="dry_run", verified=False))
        wizard._handle_new_order_confirm(key, "confirm")
        req = desk.execute.call_args[0][0]
        self.assertEqual(req["order_type"], "market")
        self.assertNotIn("price", req)

    def test_other_exchange_skips_market_type(self) -> None:
        from plugins.trade.wizard import TradeWizard

        desk = mock.Mock()
        desk.capabilities.return_value = ["new_order"]
        wizard = TradeWizard(tradedesk=desk)
        key = ("x",)
        state = wizard._state_for(key)
        state.exchange = "edgex"
        state.account = "amiroo"
        state.symbol = "BTC"
        screen = wizard._handle_new_order_side(key, "side:buy")
        self.assertEqual(screen.state, "awaiting_volume")
        self.assertEqual(state.order.get("order_type"), "limit")


if __name__ == "__main__":
    unittest.main()
