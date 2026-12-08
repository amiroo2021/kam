from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.trade.agents import x_aftermath_agent as aftermath  # noqa: E402
from plugins.trade.agents._aftermath_sui_transport import (  # noqa: E402
    AFTERMATH_SUI_DIRECT_MAX_ORDERS_PER_PTB,
    map_events_to_children,
)


def _posted(client: str, order_id: str, size: str = "43000") -> dict:
    return {
        "type": "0x3::events::PostedOrder",
        "json": {
            "account_id": "672",
            "ch_id": "0xabc",
            "client_order_id": client,
            "order_id": order_id,
            "order_size": size,
        },
    }


class AftermathEffectsMappingTests(unittest.TestCase):
    def test_posted_order_confirms_resting_child(self) -> None:
        mapped = map_events_to_children(
            [_posted("100", "oid-1")],
            [{"index": 0, "clientOrderId": "100", "side": "buy", "price": 10, "amount": 1}],
            account_id="672",
            market_id="0xabc",
        )
        self.assertEqual(mapped["confirmed_count"], 1)
        self.assertEqual(mapped["unknown_count"], 0)
        self.assertEqual(mapped["children"][0]["state"], "resting")
        self.assertEqual(mapped["children"][0]["order_id"], "oid-1")

    def test_ptb_success_without_child_events_stays_unknown(self) -> None:
        mapped = map_events_to_children(
            [{"type": "0x3::events::SettledFunding", "json": {"account_id": "672", "ch_id": "0xabc"}}],
            [{"index": 0, "clientOrderId": "100", "side": "buy", "amount": 1}],
            account_id="672",
            market_id="0xabc",
        )
        self.assertEqual(mapped["confirmed_count"], 0)
        self.assertEqual(mapped["unknown_count"], 1)
        self.assertEqual(mapped["children"][0]["state"], "unknown")

    def test_immediate_taker_fill_confirms_without_open_order(self) -> None:
        mapped = map_events_to_children(
            [{"type": "0x3::events::FilledTakerOrder", "json": {
                "taker_account_id": "672", "ch_id": "0xabc",
                "base_asset_delta_bid": "43000", "base_asset_delta_ask": "0",
            }}],
            [{"index": 0, "clientOrderId": "100", "side": "buy", "amount": 1}],
            account_id="672",
            market_id="0xabc",
        )
        self.assertEqual(mapped["children"][0]["state"], "filled")

    def test_partial_fill_uses_remaining(self) -> None:
        mapped = map_events_to_children(
            [
                _posted("100", "oid-1", "100"),
                {"type": "0x3::events::FilledMakerOrders", "json": {
                    "events": [{"order_id": "oid-1", "size": "40", "sizeRemaining": "60", "accountId": "672"}],
                }},
            ],
            [{"index": 0, "clientOrderId": "100", "side": "buy", "amount": 1}],
            account_id="672",
        )
        self.assertEqual(mapped["children"][0]["state"], "partial")
        self.assertEqual(mapped["children"][0]["remaining_size"], 60)

    def test_execution_failure_status(self) -> None:
        self.assertEqual(aftermath._effects_execution_status({"effects": {"status": "FAILURE"}}), "FAILURE")
        self.assertEqual(aftermath._effects_execution_status({"effects": {"status": "SUCCESS"}}), "SUCCESS")
        self.assertEqual(aftermath._effects_execution_status({}), "UNKNOWN")

    def test_failed_effects_do_not_confirm_children(self) -> None:
        creds = {"account_id": "672", "account": "bitget"}
        with mock.patch.object(aftermath, "_query_sui_transaction", return_value={"effects": {"status": "FAILURE"}}):
            accepted, rows, _, remaining = aftermath._verify_ladder_children(
                creds,
                "0xabc",
                [{"clientOrderId": "1", "price": 1, "amount": 1, "side": "buy"}],
                attempts=1,
                delay_seconds=0,
                transaction_digest="2fdNtK7ZozEnt8bGUMyDy4FzKABwoce2Svsy6CoEW3qJ",
            )
        self.assertEqual(accepted, 0)
        self.assertEqual(len(remaining), 1)
        self.assertEqual(rows, [])

    def test_effects_resting_skips_open_order_requirement(self) -> None:
        creds = {"account_id": "672", "account": "bitget"}
        tx = {
            "effects": {
                "status": "SUCCESS",
                "events": {"nodes": [_posted("100", "oid-9")]},
            }
        }
        with mock.patch.object(aftermath, "_query_sui_transaction", return_value=tx), \
             mock.patch.object(aftermath, "_open_orders_for", side_effect=AssertionError("open orders should not be required")):
            accepted, rows, _, remaining = aftermath._verify_ladder_children(
                creds,
                "0xabc",
                [{"clientOrderId": "100", "price": 10, "amount": 1, "side": "buy"}],
                attempts=1,
                delay_seconds=0,
                transaction_digest="2fdNtK7ZozEnt8bGUMyDy4FzKABwoce2Svsy6CoEW3qJ",
            )
        self.assertEqual(accepted, 1)
        self.assertEqual(remaining, [])
        self.assertEqual(rows[0]["effects_state"], "resting")

    def test_sui_direct_batch_cap_is_ten(self) -> None:
        self.assertEqual(AFTERMATH_SUI_DIRECT_MAX_ORDERS_PER_PTB, 10)
        with mock.patch.dict(os.environ, {"AFTERMATH_SUBMISSION_TRANSPORT": "sui_direct", "AFTERMATH_LADDER_BATCH_SIZE": "20"}, clear=False):
            self.assertEqual(aftermath._ladder_batch_size(), 10)
        with mock.patch.dict(os.environ, {"AFTERMATH_SUBMISSION_TRANSPORT": "aftermath_api", "AFTERMATH_LADDER_BATCH_SIZE": "20"}, clear=False):
            self.assertEqual(aftermath._ladder_batch_size(), 20)
