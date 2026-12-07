from __future__ import annotations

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
        pause = mock.patch.object(azverse, "_AZVERSE_SEQUENTIAL_PAUSE_S", 0)
        pause.start()
        self.addCleanup(pause.stop)

    def _live(self):
        return mock.patch.dict(os.environ, {"AZVERSE_WRITE_ENABLED": "1", "AZVERSE_DRY_RUN": "0"}, clear=False)

    def _creds(self):
        return {"account": "amiroo", "api_key": "key", "secret": "secret", "api_base": azverse.DEFAULT_API_BASE}

    def _seq_transport(self, calls, *, fail_create=None):
        def fake(_creds, method, path, query=None, body=None):
            calls.append(path)
            if path == azverse.ORDER_CREATE_BATCH_PATH:
                raise AssertionError("create-batch must not be used")
            if path == azverse.ORDER_CREATE_PATH:
                if fail_create is not None:
                    raise fail_create
                n = calls.count(azverse.ORDER_CREATE_PATH)
                return str(1000 + n)
            if path == azverse.ORDER_DETAIL_PATH:
                return {"orderId": str((query or {}).get("orderId") or ""), "state": "PLACED", "symbol": "btc_usdt", "orderSide": "BUY"}
            return {"items": [], "total": 0}

        return fake

    def _live_ladder(self, n, volume, fake):
        with self._live(), mock.patch.object(azverse, "_lookup_credentials", return_value=self._creds()), mock.patch.object(
            azverse, "_symbol_rows", return_value=[_btc_row()]
        ), mock.patch.object(azverse, "_fetch_open_orders", return_value=[]), mock.patch.object(
            azverse, "_signed_request", side_effect=fake
        ):
            return azverse.execute(
                {
                    "operation": "ladder",
                    "account": "amiroo",
                    "symbol": "btc_usdt",
                    "side": "buy",
                    "distribution": "uniform",
                    "order_count": str(n),
                    "total_volume": str(volume),
                    "start_price": "100",
                    "end_price": "90",
                }
            )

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
        code = None
        with mock.patch.object(azverse, "_fetch_open_orders", return_value=zec_opens), mock.patch.object(
            azverse, "_find_symbol_row", return_value=_btc_row()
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

    def test_sequential_ladders_mocked_sizes(self) -> None:
        for n in (2, 10, 20, 50, 100, 200):
            calls = []
            response = self._live_ladder(n, n * 0.01, self._seq_transport(calls))
            self.assertTrue(response.success, (n, getattr(response, "error", None)))
            self.assertEqual(calls.count(azverse.ORDER_CREATE_PATH), n, n)
            self.assertEqual(calls.count(azverse.ORDER_CREATE_BATCH_PATH), 0, n)
            self.assertEqual(response.ladder.accepted_child_count, n, n)
            self.assertEqual(response.data.get("unsubmitted"), 0, n)
            self.assertEqual(response.data.get("unknown"), 0, n)

    def test_timeout_does_not_retry_create(self) -> None:
        calls = []
        response = self._live_ladder(2, 0.02, self._seq_transport(calls, fail_create=RuntimeError("timed out")))
        self.assertFalse(response.success)
        self.assertEqual(response.error.code, "ORDER_STATUS_UNKNOWN")
        self.assertEqual(calls.count(azverse.ORDER_CREATE_PATH), 1)
        self.assertEqual(response.data.get("unsubmitted"), 1)
        self.assertEqual(response.data.get("unknown"), 1)

    def test_rate_limit_429_stops_without_resubmit(self) -> None:
        calls = []
        err = azverse.AzverseRateLimitError("AZverse HTTP 429", retry_after=1, locked=False)
        response = self._live_ladder(2, 0.02, self._seq_transport(calls, fail_create=err))
        self.assertEqual(calls.count(azverse.ORDER_CREATE_PATH), 1)
        self.assertEqual(response.error.code, "ORDER_STATUS_UNKNOWN")
        self.assertNotIn(azverse.ORDER_CREATE_BATCH_PATH, calls)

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

    def test_create_string_order_id_is_parsed(self) -> None:
        self.assertEqual(azverse._order_id_from_payload("554845056780618880"), "554845056780618880")
        self.assertEqual(azverse._order_id_from_payload({"orderId": "555"}), "555")
        self.assertIsNone(azverse._order_id_from_payload(True))

    def test_extract_none_items_is_empty(self) -> None:
        self.assertEqual(azverse._extract_order_rows({"page": 1, "ps": 20, "total": 0, "items": None}), [])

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
            with mock.patch.object(azverse, "_find_symbol_row", return_value=_btc_row()), mock.patch.object(
                azverse, "_open_count_for_market", return_value=0
            ):
                code = azverse._preflight_ladder(
                    self._creds(),
                    native="btc_usdt",
                    instrument=azverse._instrument_dict(_btc_row()),
                    children=[{"origQty": "0.001"}] * n,
                )
            if n > 200:
                self.assertEqual(code, "MAX_OPEN_ORDERS", n)
            else:
                self.assertIsNone(code, n)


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
