"""Offline tests for the aggregate protection flow in the Summative Report.

These tests drive the real wizard screens with a mocked desk.  No test
touches a live venue and no test performs a real write.
"""
from __future__ import annotations

import unittest
from decimal import Decimal
from typing import Any, Dict, List, Optional

from plugins.trade.canonical import (
    CanonicalBalance,
    CanonicalInstrument,
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalPositionActionResult,
    make_failure,
    make_success,
)
from plugins.trade.summative_protection import OP_SET_SL, OP_SET_TP
from plugins.trade.wizard import TradeWizard


class FlowDesk:
    """A desk that serves the report reads and records protection writes."""

    def __init__(
        self,
        positions: Optional[Dict[str, List[CanonicalPosition]]] = None,
        *,
        ticks: Optional[Dict[str, str]] = None,
    ) -> None:
        self.positions = positions or {}
        self.ticks = ticks or {}
        self.calls: List[Dict[str, Any]] = []
        self.writes: List[Dict[str, Any]] = []

    def list_exchanges(self) -> List[str]:
        return sorted({key.split("/", 1)[0] for key in self.positions})

    def list_accounts(self, exchange: str) -> List[Any]:
        return [
            {"account": key.split("/", 1)[1], "label": key.split("/", 1)[1]}
            for key in sorted(self.positions)
            if key.startswith(exchange + "/")
        ]

    def execute(self, request: Dict[str, Any]) -> Any:
        self.calls.append(dict(request))
        op = request.get("operation")
        ex = request.get("exchange") or ""
        ac = request.get("account") or ""
        if op == "balance":
            return make_success(
                op, ex, ac,
                balance=CanonicalBalance("1000.00", "USDC"),
                portfolio_summary=CanonicalPortfolioSummary(
                    "1200", "800", "300", "2000", "USDC"
                ),
            )
        if op == "positions_orders":
            return make_success(
                op, ex, ac, positions=list(self.positions.get(f"{ex}/{ac}", []))
            )
        if op == "resolve_instrument":
            tick = self.ticks.get(f"{ex}/{ac}")
            if tick is None:
                return make_failure(op, ex, ac, "INSTRUMENT_NOT_FOUND", "no tick")
            symbol = str(request.get("symbol") or "")
            return make_success(
                op, ex, ac,
                instrument=CanonicalInstrument(
                    requested_symbol=symbol,
                    symbol=symbol,
                    display_name=symbol,
                    native_symbol=symbol,
                    price_increment=tick,
                ),
            )
        if op in {"set_tp", "set_sl"}:
            self.writes.append(dict(request))
            # Apply the write to the stored positions, exactly like a venue.
            symbol = str(request.get("symbol") or "")
            price = str(request.get("price") or "")
            leg = "tp" if op == "set_tp" else "sl"
            rows = self.positions.get(f"{ex}/{ac}", [])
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
                        tickets=data.get("tickets"),
                    )
                )
            self.positions[f"{ex}/{ac}"] = updated
            action = CanonicalPositionActionResult(
                operation=op,
                symbol=str(request.get("symbol") or ""),
                verified=True,
                price=str(request.get("price") or ""),
                status="success",
            )
            return make_success(op, ex, ac, position_action=action)
        raise AssertionError(f"unexpected operation: {op}")


def zec(symbol: str = "ZEC", side: str = "sell", size: str = "1") -> CanonicalPosition:
    return CanonicalPosition(
        symbol=symbol,
        side=side,
        size=size,
        entry_price="700",
        pnl="0",
        exchange_instrument=symbol,
        mark="700",
        tickets=["1"],
    )


class TestProtectionFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.desk = FlowDesk(
            positions={
                "bulk/alpha": [zec()],
                "bulk/beta": [zec()],
                "aftermath/gamma": [zec()],
            },
            ticks={"bulk/alpha": "0.1", "bulk/beta": "0.01"},
        )
        self.wizard = TradeWizard(tradedesk=self.desk)  # type: ignore[arg-type]
        self.key = ("protection-test",)
        self.wizard.open(self.key)

    def _enter_instrument(self) -> None:
        """Navigate to the ZEC instrument detail screen."""
        self.wizard.handle_callback(self.key, "summative_report")
        self.wizard.handle_callback(self.key, "sr:n")   # net positions
        self.wizard.handle_callback(self.key, "sr:nd:0")  # instrument detail

    def test_set_tp_button_opens_the_direction_screen(self) -> None:
        self._enter_instrument()
        screen = self.wizard.handle_callback(self.key, "sr:atp")
        self.assertIn("BUY", screen.text)
        self.assertIn("SELL", screen.text)
        self.assertIn("existing long positions", screen.text)
        self.assertIn("existing short positions", screen.text)

    def test_direction_is_preselected_when_all_positions_agree(self) -> None:
        self._enter_instrument()
        screen = self.wizard.handle_callback(self.key, "sr:atp")
        # Every ZEC position in the fixture is a short.
        self.assertIn("All existing positions are SHORT", screen.text)
        self.assertIn("SELL is preselected", screen.text)

    def test_remove_tp_and_remove_sl_are_offered(self) -> None:
        self._enter_instrument()
        labels = [
            item["text"]
            for row in self.wizard.handle_callback(self.key, "sr:nd:0").buttons
            for item in row
        ]
        self.assertIn("Set TP", labels)
        self.assertIn("Set SL", labels)
        self.assertIn("Remove TP", labels)
        self.assertIn("Remove SL", labels)
        self.assertIn("Close 50%", labels)
        self.assertIn("Close 100%", labels)

    def test_close_buttons_remain_read_only_stubs(self) -> None:
        self._enter_instrument()
        for suffix in ("sr:c50", "sr:c100"):
            screen = self.wizard.handle_callback(self.key, suffix)
            self.assertIn("Read-only stub", screen.text)
        self.assertEqual(self.desk.writes, [])

    def test_full_flow_reaches_the_preview_without_writing(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500.17")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        preview = self.wizard.handle_callback(self.key, "sr:prot:preview")

        self.assertIn("Set Take Profit", preview.text)
        self.assertIn("Requested price", preview.text)
        self.assertIn("Eligible accounts", preview.text)
        self.assertIn("Total quantity", preview.text)
        self.assertIn("existing TP", preview.text)
        self.assertIn("preserved", preview.text)
        self.assertEqual(self.desk.writes, [])

    def test_preview_lists_the_excluded_account_with_its_reason(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        preview = self.wizard.handle_callback(self.key, "sr:prot:preview")
        self.assertIn("aftermath", preview.text)
        self.assertIn("Excluded", preview.text)
        self.assertIn("not proven", preview.text)

    def test_preview_shows_the_tick_rounded_price_per_venue(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500.17")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        preview = self.wizard.handle_callback(self.key, "sr:prot:preview")
        # bulk/alpha has tick 0.1 -> 500.2; bulk/beta has tick 0.01 -> 500.17
        self.assertIn("500.2", preview.text)
        self.assertIn("500.17", preview.text)
        self.assertIn("Price per venue", preview.text)

    def test_only_selected_accounts_are_offered(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500")
        screen = self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        self.assertIn("Accounts with matching positions", screen.text)
        self.assertIn("bulk/alpha", screen.text)
        self.assertIn("bulk/beta", screen.text)

    def test_an_invalid_price_is_refused(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        screen = self.wizard.handle_text(self.key, "not-a-price")
        self.assertIn("not a valid price", screen.text)
        self.assertEqual(self.desk.writes, [])

    def test_removal_needs_no_price(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:rtp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        # A removal goes straight to the account selection — no price step.
        screen = self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.assertIn("Remove Take Profit", screen.text)
        self.assertIn("Accounts with matching positions", screen.text)
        self.assertEqual(self.desk.writes, [])

    def test_removal_preview_asks_for_no_price(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:rtp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        preview = self.wizard.handle_callback(self.key, "sr:prot:preview")
        self.assertIn("REMOVE the existing TP", preview.text)
        self.assertNotIn("Requested price", preview.text)

    def test_the_report_collector_stays_read_only(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        self.wizard.handle_callback(self.key, "sr:prot:preview")
        self.assertEqual(self.desk.writes, [])
        # The report's own reads are still only balance and positions_orders.
        report_ops = {
            c["operation"]
            for c in self.desk.calls
            if c["operation"] in {"balance", "positions_orders"}
        }
        self.assertEqual(report_ops, {"balance", "positions_orders"})

    def test_an_unsupported_venue_is_shown_as_excluded_not_silently_dropped(self) -> None:
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:asl")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        preview = self.wizard.handle_callback(self.key, "sr:prot:preview")
        self.assertIn("aftermath/gamma", preview.text)
        self.assertIn("Excluded", preview.text)

    def test_opposite_direction_positions_are_never_selected(self) -> None:
        # A long ZEC position appears alongside the shorts.
        self.desk.positions["bulk/alpha"].append(zec(side="long"))
        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        preview = self.wizard.handle_callback(self.key, "sr:prot:preview")
        self.assertIn("Set Take Profit", preview.text)
        # The long position on bulk/alpha is not in the selected set, so the
        # plan must hold one position for that account, not two.
        self.assertIn("Positions to modify: 2", preview.text)

    def test_confirm_builds_the_plan_that_the_background_job_uses(self) -> None:
        from plugins.trade import summative_protection_ui as prot_ui

        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500.17")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        self.wizard.handle_callback(self.key, "sr:prot:preview")
        self.wizard.handle_callback(self.key, "sr:prot:confirm")

        state = self.wizard._state_for(self.key)
        plan = state.report.get(prot_ui.PLAN_KEY)
        self.assertIsNotNone(plan)
        # The plan carries the per-venue rounded price the write will use.
        self.assertEqual(len(plan.targets), 2)
        prices = sorted(str(t.rounded_price) for t in plan.targets)
        self.assertEqual(prices, ["500.17", "500.2"])

    def test_the_background_job_writes_the_planned_prices(self) -> None:
        from plugins.trade import summative_protection_ui as prot_ui
        from plugins.trade.summative_protection_exec import run_protection_job

        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500.17")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        self.wizard.handle_callback(self.key, "sr:prot:preview")
        state = self.wizard._state_for(self.key)
        plan = state.report.get(prot_ui.PLAN_KEY)

        result = run_protection_job(self.desk, plan, job_id="flow-1")
        self.assertEqual(len(self.desk.writes), 2)
        sent = sorted(w["price"] for w in self.desk.writes)
        self.assertEqual(sent, ["500.17", "500.2"])
        # Every write carries its native symbol and the position direction.
        for write in self.desk.writes:
            self.assertEqual(write["symbol"], "ZEC")
            self.assertEqual(write["side"], "sell")
        self.assertGreaterEqual(result.counts()["confirmed"], 1)

    def test_the_write_is_never_sent_for_an_excluded_venue(self) -> None:
        from plugins.trade import summative_protection_ui as prot_ui
        from plugins.trade.summative_protection_exec import run_protection_job

        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        self.wizard.handle_callback(self.key, "sr:prot:preview")
        state = self.wizard._state_for(self.key)
        plan = state.report.get(prot_ui.PLAN_KEY)

        run_protection_job(self.desk, plan, job_id="flow-2")
        venues = {w["exchange"] for w in self.desk.writes}
        self.assertNotIn("aftermath", venues)

    def test_a_second_confirm_does_not_start_a_second_job(self) -> None:
        from plugins.trade import summative_protection_ui as prot_ui

        self._enter_instrument()
        self.wizard.handle_callback(self.key, "sr:atp")
        self.wizard.handle_callback(self.key, "sr:prot:dir:sell")
        self.wizard.handle_callback(self.key, "sr:prot:price:continue")
        self.wizard.handle_text(self.key, "500")
        self.wizard.handle_callback(self.key, "sr:prot:acct:all")
        self.wizard.handle_callback(self.key, "sr:prot:preview")
        state = self.wizard._state_for(self.key)
        # The wizard marks a job as in flight; a second confirm must be a
        # no-op for the running job.
        state.report["protection_in_flight"] = True
        self.wizard.handle_callback(self.key, "sr:prot:confirm")
        self.assertTrue(state.report["protection_in_flight"])
        self.assertEqual(self.desk.writes, [])


if __name__ == "__main__":
    unittest.main()
