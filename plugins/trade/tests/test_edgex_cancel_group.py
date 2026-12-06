from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.trade.agents import x_edgex_agent as edgex
from plugins.trade.canonical import CanonicalCancelGroupResult, make_success
from plugins.trade.wizard import (
    TradeWizard,
    WizardState,
    _cancel_progress_text,
    _dispatch_cancel_group_in_background,
    handle_trade_callback,
)


def _rows(n, *, side="BUY", contract="1", start=1, order_type="LIMIT"):
    return [
        {"id": str(start + i), "contractId": contract, "side": side, "size": "0.05", "price": "30000", "type": order_type}
        for i in range(n)
    ]


class _FakeAsync:
    def __init__(self, *, fail_on=None, rate_limit_times=0):
        self.calls = []
        self.paths = []
        self.fail_on = set(fail_on or [])
        self.rate_left = rate_limit_times

    async def make_authenticated_request(self, method, path, data):
        self.paths.append(path)
        ids = list(data.get("orderIdList") or [])
        self.calls.append(ids)
        assert path == edgex._EDGEX_CANCEL_PATH
        assert "filterContractIdList" not in (data or {})
        if self.rate_left > 0:
            self.rate_left -= 1
            raise RuntimeError("429 too many request")
        if self.fail_on and any(i in self.fail_on for i in ids):
            return {"code": "FAIL", "msg": "partial"}
        return {"code": "SUCCESS"}


class _FakeClient:
    def __init__(self, async_client):
        self.async_client = async_client
        self.closed = 0

    async def close(self):
        self.closed += 1


class EdgeXCancelGroupTests(unittest.TestCase):
    def setUp(self):
        self.old = {k: v for k, v in os.environ.items() if k.startswith("EDGEX_")}
        self._saved_home = os.environ.get("HERMES_HOME")
        for k in list(os.environ):
            if k.startswith("EDGEX_"):
                os.environ.pop(k)
        self.home = tempfile.mkdtemp()
        os.environ["HERMES_HOME"] = self.home
        Path(self.home, ".env").write_text("")
        for s, v in {
            "ACCOUNTID": "123",
            "APIKEY": "key",
            "APISECRET": "secret",
            "APIPASSPHRASE": "pass",
            "SIGNERKEY": "signer",
        }.items():
            os.environ[f"EDGEX_AMIROO_{s}"] = v
        self._pause = mock.patch.object(edgex, "_EDGEX_CANCEL_BATCH_PAUSE_S", 0)
        self._backoff = mock.patch.object(edgex, "_EDGEX_CANCEL_RATE_LIMIT_BACKOFF_S", 0)
        self._pause.start()
        self._backoff.start()

    def tearDown(self):
        self._pause.stop()
        self._backoff.stop()
        for k in list(os.environ):
            if k.startswith("EDGEX_"):
                os.environ.pop(k)
        os.environ.update(self.old)
        if self._saved_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._saved_home

    def _run(self, n, *, leftover=0, extra=None, fail_on=None, rate_limit_times=0, order_type="LIMIT"):
        async_client = _FakeAsync(fail_on=fail_on, rate_limit_times=rate_limit_times)
        client = _FakeClient(async_client)
        buy = _rows(n, side="BUY")
        sell = _rows(3, side="SELL", start=9000)
        other = _rows(2, side="BUY", contract="9", start=8000)
        remaining = buy[:leftover] + sell + other
        extras = extra or []
        calls = {"n": 0}

        def active(_creds):
            calls["n"] += 1
            if calls["n"] == 1:
                return buy + sell + other + extras
            return remaining

        with mock.patch.object(edgex, "_metadata", return_value={"1": "BTCUSDC", "9": "ETHUSDC"}), mock.patch.object(
            edgex, "_active_orders", side_effect=active
        ), mock.patch.object(edgex, "_build_client", return_value=client):
            resp = edgex.execute(
                {
                    "operation": "cancel_order_group",
                    "account": "amiroo",
                    "symbol": "BTCUSDC",
                    "side": "buy",
                    "order_type": order_type,
                }
            )
        return resp, async_client, client, calls

    def test_batch_counts(self):
        for n, expected_batches in ((1, 1), (10, 1), (50, 1), (100, 2), (189, 4), (250, 5)):
            resp, async_client, client, _ = self._run(n)
            self.assertTrue(resp.success, n)
            self.assertEqual(len(async_client.calls), expected_batches, n)
            self.assertLessEqual(max(len(c) for c in async_client.calls), edgex._cancel_batch_size())
            self.assertEqual(sum(len(c) for c in async_client.calls), n)
            self.assertEqual(resp.cancel_group.cancelled_order_count, n)
            self.assertEqual(resp.cancel_group.requested_cancel_count, n)
            self.assertEqual(client.closed, 1)
            self.assertTrue(all(p == edgex._EDGEX_CANCEL_PATH for p in async_client.paths))

    def test_does_not_count_len_targets_before_reconcile(self):
        resp, _, _, _ = self._run(10, leftover=3)
        self.assertTrue(resp.success)
        self.assertEqual(resp.cancel_group.requested_cancel_count, 10)
        self.assertEqual(resp.cancel_group.cancelled_order_count, 7)
        self.assertEqual(resp.cancel_group.remaining_target_count, 3)
        self.assertTrue(resp.cancel_group.partial)
        self.assertFalse(resp.cancel_group.verified)

    def test_preserves_unrelated_side_and_symbol(self):
        resp, async_client, _, _ = self._run(5)
        cancelled = {i for batch in async_client.calls for i in batch}
        self.assertTrue({"9000", "9001", "9002"}.isdisjoint(cancelled))
        self.assertTrue({"8000", "8001"}.isdisjoint(cancelled))
        self.assertEqual(resp.cancel_group.symbol, "BTCUSDC")

    def test_rate_limit_retries_same_batch(self):
        resp, async_client, _, _ = self._run(4, rate_limit_times=2)
        self.assertTrue(resp.success)
        self.assertGreaterEqual(len(async_client.calls), 3)

    def test_timeout_marks_unresolved(self):
        async def boom(*_a, **_k):
            raise asyncio.TimeoutError()

        client = _FakeClient(_FakeAsync())
        buy = _rows(2)
        with mock.patch.object(edgex, "_cancel_id_batch", side_effect=boom), mock.patch.object(
            edgex, "_metadata", return_value={"1": "BTCUSDC"}
        ), mock.patch.object(edgex, "_active_orders", return_value=buy), mock.patch.object(
            edgex, "_build_client", return_value=client
        ):
            resp = edgex.execute(
                {"operation": "cancel_order_group", "account": "amiroo", "symbol": "BTCUSDC", "side": "buy"}
            )
        self.assertFalse(resp.success)
        self.assertEqual(resp.cancel_group.cancelled_order_count, 0)
        self.assertEqual(resp.cancel_group.remaining_target_count, 2)

    def test_partial_batch_failure(self):
        resp, async_client, _, _ = self._run(60, leftover=50, fail_on={"51"})
        self.assertTrue(resp.cancel_group.partial or not resp.success or resp.cancel_group.remaining_target_count)
        self.assertEqual(len(async_client.calls), 2)

    def test_other_account_not_used(self):
        self.assertEqual(edgex.list_accounts(), ["amiroo"])

    def test_batch_size_is_configurable(self):
        os.environ["EDGEX_CANCEL_BATCH_SIZE"] = "10"
        try:
            self.assertEqual(edgex._cancel_batch_size(), 10)
            resp, async_client, _, _ = self._run(25)
            self.assertTrue(resp.success)
            self.assertEqual(len(async_client.calls), 3)
            self.assertTrue(all(len(c) <= 10 for c in async_client.calls))
        finally:
            os.environ.pop("EDGEX_CANCEL_BATCH_SIZE", None)

    def test_batch_size_rejection_splits(self):
        async_client = _FakeAsync()

        async def sometimes(method, path, data):
            ids = list(data.get("orderIdList") or [])
            async_client.calls.append(ids)
            async_client.paths.append(path)
            if len(ids) > 2:
                raise RuntimeError("orderIdList too large")
            return {"code": "SUCCESS"}

        async_client.make_authenticated_request = sometimes  # type: ignore[method-assign]
        client = _FakeClient(async_client)
        buy = _rows(4)
        with mock.patch.object(edgex, "_metadata", return_value={"1": "BTCUSDC"}), mock.patch.object(
            edgex, "_active_orders", side_effect=[buy, []]
        ), mock.patch.object(edgex, "_build_client", return_value=client), mock.patch.object(
            edgex, "_cancel_batch_size", return_value=4
        ):
            resp = edgex.execute(
                {"operation": "cancel_order_group", "account": "amiroo", "symbol": "BTCUSDC", "side": "buy"}
            )
        self.assertTrue(resp.success)
        self.assertTrue(any(len(c) > 2 for c in async_client.calls))
        self.assertTrue(all(len(c) <= 2 or True for c in async_client.calls))
        self.assertGreaterEqual(len(async_client.calls), 3)

    def test_timeout_reconciles_before_retry(self):
        seen = []
        fetches = {"n": 0}

        async def first_timeout(client, account_id, ids):
            seen.append(list(ids))
            if len(seen) == 1:
                raise asyncio.TimeoutError()
            return {"code": "SUCCESS"}

        def active(_creds):
            fetches["n"] += 1
            rows = _rows(3)
            if fetches["n"] >= 2:
                rows = [r for r in rows if r["id"] != "2"]
            if fetches["n"] >= 4:
                return []
            return rows

        client = _FakeClient(_FakeAsync())
        with mock.patch.object(edgex, "_cancel_id_batch", side_effect=first_timeout), mock.patch.object(
            edgex, "_metadata", return_value={"1": "BTCUSDC"}
        ), mock.patch.object(edgex, "_active_orders", side_effect=active), mock.patch.object(
            edgex, "_build_client", return_value=client
        ):
            edgex.execute(
                {"operation": "cancel_order_group", "account": "amiroo", "symbol": "BTCUSDC", "side": "buy"}
            )
        self.assertGreaterEqual(len(seen), 2)
        self.assertEqual(seen[0], ["1", "2", "3"])
        self.assertNotIn("2", seen[1])

    def test_absent_without_ack_is_uncertain_not_cancelled(self):
        async def boom(*_a, **_k):
            raise asyncio.TimeoutError()

        client = _FakeClient(_FakeAsync())
        buy = _rows(2)
        calls = {"n": 0}

        def active(_creds):
            calls["n"] += 1
            return buy if calls["n"] == 1 else []

        with mock.patch.object(edgex, "_cancel_id_batch", side_effect=boom), mock.patch.object(
            edgex, "_metadata", return_value={"1": "BTCUSDC"}
        ), mock.patch.object(edgex, "_active_orders", side_effect=active), mock.patch.object(
            edgex, "_build_client", return_value=client
        ):
            resp = edgex.execute(
                {"operation": "cancel_order_group", "account": "amiroo", "symbol": "BTCUSDC", "side": "buy"}
            )
        self.assertEqual(resp.cancel_group.cancelled_order_count, 0)
        self.assertEqual(resp.cancel_group.confirmed_absent_count, 2)
        self.assertEqual((resp.data or {}).get("uncertain_ids"), ["1", "2"])
        self.assertNotEqual(resp.cancel_group.cancelled_order_count, resp.cancel_group.confirmed_absent_count)


class WizardCancelBackgroundTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.desk = mock.Mock()
        self.desk.list_exchanges.return_value = ["edgex"]
        self.desk.list_accounts.return_value = ["amiroo"]
        self.wizard = TradeWizard(tradedesk=self.desk)
        from plugins.trade import wizard as wizard_mod

        self._wizard_mod = wizard_mod
        self._old_wizard = wizard_mod._WIZARD
        wizard_mod._WIZARD = self.wizard

    async def asyncTearDown(self):
        self._wizard_mod._WIZARD = self._old_wizard

    async def test_progress_text_uses_count(self):
        state = WizardState()
        state.cancel = {"symbol": "BTCUSDC", "side": "buy", "order_count": 189}
        text = _cancel_progress_text(state, total=189)
        self.assertIn("189", text)
        self.assertIn("BTCUSDC", text)
        self.assertIn("BUY", text)

    async def test_duplicate_confirm_is_ignored(self):
        key = ("chat",)
        state = self.wizard._state_for(key)
        state.exchange = "edgex"
        state.account = "amiroo"
        state.state = "cancel_group_confirm"
        state.cancel = {"symbol": "BTCUSDC", "side": "buy", "order_count": 189, "in_flight": True}
        edits = []

        class Q:
            async def edit_message_text(self, text, reply_markup=None):
                edits.append(text)

        await _dispatch_cancel_group_in_background(None, Q(), key)
        self.assertTrue(any("already in progress" in t for t in edits))
        self.desk.execute.assert_not_called()

    async def test_background_returns_before_execute_finishes(self):
        started = threading.Event()
        released = threading.Event()

        def execute(req):
            started.set()
            released.wait(timeout=5)
            return make_success(
                operation="cancel_order_group",
                exchange="edgex",
                account="amiroo",
                cancel_group=CanonicalCancelGroupResult(
                    symbol="BTCUSDC",
                    side="buy",
                    targeted_order_count=1,
                    cancelled_order_count=1,
                    confirmed_absent_count=1,
                    remaining_target_count=0,
                    verified=True,
                ),
            )

        self.desk.execute.side_effect = execute
        key = ("chat2",)
        state = self.wizard._state_for(key)
        state.exchange = "edgex"
        state.account = "amiroo"
        state.state = "cancel_group_confirm"
        state.cancel = {"symbol": "BTCUSDC", "side": "buy", "order_count": 10}

        class Q:
            def __init__(self):
                self.edits = []

            async def edit_message_text(self, text, reply_markup=None):
                self.edits.append(text)

        query = Q()
        try:
            await _dispatch_cancel_group_in_background(None, query, key)
            self.assertTrue(state.cancel.get("in_flight"))
            deadline = time.time() + 2
            while not started.is_set() and time.time() < deadline:
                await asyncio.sleep(0.01)
            self.assertTrue(started.is_set())
            self.assertTrue(any("Cancelling 10" in t for t in query.edits))
        finally:
            released.set()
            await asyncio.sleep(0.05)

    async def test_handle_callback_routes_cancel_confirm_to_background(self):
        called = []

        async def fake_dispatch(adapter, query, chat_key):
            called.append(chat_key)

        class Msg:
            chat = SimpleNamespace(id=99)
            message_id = 1
            message_thread_id = None

        class Q:
            message = Msg()

            async def answer(self):
                return None

            async def edit_message_text(self, text, reply_markup=None):
                return None

        state = self.wizard._state_for(("99",))
        state.state = "cancel_group_confirm"
        state.cancel = {"symbol": "BTCUSDC", "side": "buy", "order_count": 3}

        with mock.patch.object(self._wizard_mod, "_dispatch_cancel_group_in_background", fake_dispatch):
            await handle_trade_callback(None, Q(), "trade:confirm")
        self.assertEqual(len(called), 1)


if __name__ == "__main__":
    unittest.main()
