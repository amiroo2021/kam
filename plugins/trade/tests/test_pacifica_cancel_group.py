"""Pacifica cancel-order-group regressions.

Covers the buy=bid / sell=ask mapping bug that made a 95-order BTC buy
group display correctly while cancellation targeted zero asks.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent.parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from plugins.trade.agents import x_pacifica_agent as pacifica  # noqa: E402
from plugins.trade.tests.telegram_confirmation import displayed_confirm
from plugins.trade.wizard import TradeWizard  # noqa: E402


def _limit_row(
    order_id: int,
    *,
    symbol: str = "BTC",
    side: str = "bid",
    price: str = "30000",
    amount: str = "0.005",
) -> Dict[str, Any]:
    return {
        "order_id": order_id,
        "symbol": symbol,
        "side": side,
        "order_type": "limit",
        "price": price,
        "initial_amount": amount,
        "filled_amount": "0",
        "cancelled_amount": "0",
        "stop_parent_order_id": None,
        "reduce_only": False,
    }


def _creds(account: str = "fibo") -> Dict[str, str]:
    return {
        "account": account,
        "address": "Addr" + account.title(),
        "agent_wallet": "Agent" + account.title(),
        "agent_private_key": "secret",
        "api_base": "https://api.pacifica.fi/api/v1",
    }


class TestPacificaCancelGroupMapping(unittest.TestCase):
    def test_book_side_maps_buy_to_bid_not_ask(self) -> None:
        self.assertEqual(pacifica._pacifica_book_side("buy"), "bid")
        self.assertEqual(pacifica._pacifica_book_side("long"), "bid")
        self.assertEqual(pacifica._pacifica_book_side("bid"), "bid")
        self.assertEqual(pacifica._pacifica_book_side("sell"), "ask")
        self.assertEqual(pacifica._pacifica_book_side("short"), "ask")
        self.assertEqual(pacifica._pacifica_book_side("ask"), "ask")

    def test_display_and_cancel_select_the_same_ids(self) -> None:
        rows = [_limit_row(i) for i in range(1, 96)]
        groups = pacifica._aggregate_open_orders(rows)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].side, "buy")
        self.assertEqual(groups[0].order_count, 95)
        book = pacifica._pacifica_book_side(groups[0].side)
        self.assertEqual(book, "bid")
        ids = pacifica._select_open_limit_targets(rows, "BTC", book)
        self.assertEqual(ids, list(range(1, 96)))


class TestPacificaCancelGroupSizes(unittest.TestCase):
    def _run(
        self,
        n: int,
        *,
        side: str = "buy",
        book: str = "bid",
        after=None,
        cancel_ok: bool = True,
        extra_rows: List[Dict[str, Any]] | None = None,
        account: str = "fibo",
        symbol: str = "BTC",
        fail_ids: set | None = None,
        get_error: Exception | None = None,
        cancel_error: Exception | None = None,
    ):
        rows = [_limit_row(i, symbol=symbol, side=book) for i in range(1, n + 1)]
        if extra_rows:
            rows.extend(extra_rows)
        cancelled: List[int] = []

        def fake_cancel(_creds, _symbol, order_id):
            if cancel_error is not None:
                raise cancel_error
            if fail_ids and order_id in fail_ids:
                return False, "429"
            cancelled.append(order_id)
            return True, ""

        after_rows = [] if after is None else after
        get_calls = {"n": 0}

        def fake_get(_address):
            get_calls["n"] += 1
            if get_error is not None and get_calls["n"] == 1:
                return rows
            if get_error is not None and get_calls["n"] > 1:
                raise get_error
            return rows if get_calls["n"] == 1 else after_rows

        with mock.patch.object(pacifica, "_lookup_credentials", return_value=_creds(account)), \
             mock.patch.object(pacifica, "_canonical_market_symbol", return_value=symbol), \
             mock.patch.object(pacifica, "_get_open_orders", side_effect=fake_get), \
             mock.patch.object(pacifica, "_signed_cancel_order", side_effect=fake_cancel) as signed:
            resp = pacifica.execute({
                "operation": "cancel_order_group",
                "account": account,
                "symbol": symbol,
                "side": side,
            })
        return resp, cancelled, signed

    def test_sizes(self) -> None:
        for n in (1, 10, 50, 95, 100, 250):
            with self.subTest(n=n):
                resp, cancelled, signed = self._run(n)
                self.assertTrue(resp.success, msg=str(getattr(resp, "error", None)))
                cg = resp.cancel_group
                assert cg is not None
                self.assertEqual(cg.targeted_order_count, n)
                self.assertEqual(cg.cancelled_order_count, n)
                self.assertEqual(cg.remaining_target_count, 0)
                self.assertTrue(cg.verified)
                self.assertEqual(len(cancelled), n)
                self.assertEqual(signed.call_count, n)
                self.assertEqual(signed.call_args.args[1], "BTC")

    def test_buy_does_not_cancel_asks(self) -> None:
        extra = [_limit_row(9000 + i, side="ask") for i in range(10)]
        resp, cancelled, _ = self._run(5, extra_rows=extra)
        self.assertTrue(resp.success)
        self.assertEqual(sorted(cancelled), [1, 2, 3, 4, 5])
        self.assertEqual(resp.cancel_group.targeted_order_count, 5)

    def test_sell_does_not_cancel_bids(self) -> None:
        extra = [_limit_row(8000 + i, side="bid") for i in range(10)]
        resp, cancelled, _ = self._run(4, side="sell", book="ask", extra_rows=extra)
        self.assertTrue(resp.success)
        self.assertEqual(sorted(cancelled), [1, 2, 3, 4])

    def test_symbol_isolation(self) -> None:
        extra = [_limit_row(7000 + i, symbol="ETH", side="bid") for i in range(8)]
        resp, cancelled, _ = self._run(3, extra_rows=extra)
        self.assertEqual(sorted(cancelled), [1, 2, 3])
        self.assertEqual(resp.cancel_group.symbol, "BTC")

    def test_account_uses_requested_alias(self) -> None:
        seen = {}

        def lookup(alias):
            seen["alias"] = alias
            return _creds(alias)

        with mock.patch.object(pacifica, "_lookup_credentials", side_effect=lookup), \
             mock.patch.object(pacifica, "_canonical_market_symbol", return_value="BTC"), \
             mock.patch.object(pacifica, "_get_open_orders", return_value=[]), \
             mock.patch.object(pacifica, "_signed_cancel_order") as signed:
            resp = pacifica.execute({
                "operation": "cancel_order_group",
                "account": "amiroo",
                "symbol": "BTC",
                "side": "buy",
            })
        self.assertEqual(seen["alias"], "amiroo")
        signed.assert_not_called()
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "NO_MATCHING_ORDERS")
        self.assertFalse(resp.cancel_group.verified)

    def test_empty_targets_not_verified_success(self) -> None:
        resp, cancelled, signed = self._run(0)
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "NO_MATCHING_ORDERS")
        cg = resp.cancel_group
        assert cg is not None
        self.assertEqual(cg.targeted_order_count, 0)
        self.assertFalse(cg.verified)
        self.assertEqual(cg.status, "already_absent")
        signed.assert_not_called()
        self.assertEqual(cancelled, [])

    def test_buy_against_asks_is_selection_mismatch(self) -> None:
        asks = [_limit_row(i, side="ask") for i in range(1, 96)]
        with mock.patch.object(pacifica, "_lookup_credentials", return_value=_creds()), \
             mock.patch.object(pacifica, "_canonical_market_symbol", return_value="BTC"), \
             mock.patch.object(pacifica, "_get_open_orders", return_value=asks), \
             mock.patch.object(pacifica, "_signed_cancel_order") as signed:
            resp = pacifica.execute({
                "operation": "cancel_order_group",
                "account": "fibo",
                "symbol": "BTC",
                "side": "buy",
            })
        self.assertFalse(resp.success)
        self.assertEqual(resp.cancel_group.status, "selection_mismatch")
        self.assertFalse(resp.cancel_group.verified)
        self.assertEqual(resp.data.get("symbol_ask"), 95)
        self.assertEqual(resp.data.get("symbol_bid"), 0)
        signed.assert_not_called()

    def test_partial_remaining_not_verified(self) -> None:
        remaining_rows = [_limit_row(1)]
        resp, cancelled, _ = self._run(
            5, after=remaining_rows, fail_ids={1},
        )
        self.assertFalse(resp.success)
        cg = resp.cancel_group
        assert cg is not None
        self.assertEqual(cg.targeted_order_count, 5)
        self.assertEqual(cg.cancelled_order_count, 4)
        self.assertEqual(cg.remaining_target_count, 1)
        self.assertFalse(cg.verified)

    def test_verify_timeout_does_not_claim_zero_remaining(self) -> None:
        resp, cancelled, _ = self._run(
            3,
            get_error=RuntimeError("timeout"),
        )
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "VERIFICATION_FAILED")
        cg = resp.cancel_group
        assert cg is not None
        self.assertFalse(cg.verified)
        self.assertEqual(cg.remaining_target_count, 3)
        self.assertEqual(len(cancelled), 3)

    def test_order_id_alias_orderId(self) -> None:
        row = _limit_row(42)
        row.pop("order_id")
        row["orderId"] = 42
        self.assertEqual(pacifica._order_id_from_row(row), 42)
        self.assertEqual(pacifica._select_open_limit_targets([row], "BTC", "bid"), [42])


class TestWizardEmptyTargetVerification(unittest.TestCase):
    def test_empty_target_does_not_print_verification_passed(self) -> None:
        from plugins.trade.canonical import CanonicalCancelGroupResult, CanonicalResponse

        class Desk:
            def execute(self, request):
                return CanonicalResponse(
                    success=False,
                    operation="cancel_order_group",
                    exchange="pacifica",
                    account="fibo",
                    cancel_group=CanonicalCancelGroupResult(
                        symbol="BTC",
                        side="buy",
                        targeted_order_count=0,
                        cancelled_order_count=0,
                        confirmed_absent_count=0,
                        remaining_target_count=0,
                        verified=False,
                        status="already_absent",
                    ),
                )

        wiz = TradeWizard(tradedesk=Desk())
        chat_key = ("t", 1)
        state = wiz._state_for(chat_key)
        state.exchange = "pacifica"
        state.account = "fibo"
        state.cancel = {"symbol": "BTC", "side": "buy"}
        screen = wiz._handle_cancel_group_confirm(chat_key, displayed_confirm(wiz._render_cancel_confirm(chat_key)))
        self.assertIn("Verification: Failed", screen.text)
        self.assertNotIn("Verification: Passed", screen.text)
        self.assertIn("Cancellation Failed", screen.text)
        self.assertIn("Targeted: 0", screen.text)
