"""Regression tests for the Summative Report instrument-detail position list.

The instrument detail screen used to show only the first 12 contributing
positions followed by a "…and N more" line.  It must now show every
contributing position, sorted by exchange then account, with the total
count, and it must paginate automatically when the rendered message would
exceed Telegram's 4096-character limit — without omitting any position and
without re-fetching the snapshot for each page.

These tests drive the report view with a mock desk, so no test touches a
live venue and no test performs a write.
"""
from __future__ import annotations

import unittest
from decimal import Decimal
from typing import Any, Dict, List, Optional

from plugins.trade import summative_report_ui as ui
from plugins.trade.canonical import (
    CanonicalBalance,
    CanonicalInstrument,
    CanonicalPortfolioSummary,
    CanonicalPosition,
    make_success,
)
from plugins.trade.wizard import TradeWizard


TELEGRAM_MAX = 4096


def _position(
    exchange: str,
    account: str,
    side: str = "sell",
    symbol: str = "ZEC",
    size: str = "1",
    pnl: str = "12.50",
    native: Optional[str] = None,
) -> CanonicalPosition:
    return CanonicalPosition(
        symbol=symbol,
        side=side,
        size=size,
        entry_price="700",
        pnl=pnl,
        exchange_instrument=native or f"{symbol}-USD.P",
        mark="700",
        tickets=["1"],
    )


class Desk:
    """Mock desk serving a configurable set of positions.

    Positions are addressed by ``"exchange/account"`` because the report
    attributes each contributing position to the account target it came
    from, exactly as the live collector does.
    """

    def __init__(self, positions: Dict[str, List[CanonicalPosition]]) -> None:
        self.positions = positions
        self.calls: List[Dict[str, Any]] = []

    def list_exchanges(self) -> List[str]:
        return sorted({key.split("/", 1)[0] for key in self.positions})

    def list_accounts(self, exchange: str) -> List[Any]:
        out = []
        for key in sorted(self.positions):
            if key.startswith(exchange + "/"):
                name = key.split("/", 1)[1]
                out.append({"account": name, "label": name})
        return out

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
                op, ex, ac,
                positions=list(self.positions.get(f"{ex}/{ac}", [])),
            )
        if op == "resolve_instrument":
            sym = str(request.get("symbol") or "")
            return make_success(
                op, ex, ac,
                instrument=CanonicalInstrument(
                    requested_symbol=sym,
                    symbol=sym,
                    display_name=sym,
                    native_symbol=sym,
                    price_increment="0.01",
                ),
            )
        raise AssertionError(f"unexpected operation: {op}")


def _by_account(
    count: int,
    exchange: str = "bulk",
    prefix: str = "acct",
) -> Dict[str, List[CanonicalPosition]]:
    """Spread ``count`` positions over ``count`` distinct accounts."""
    return {
        f"{exchange}/{prefix}{i:03d}": [
            _position(exchange, f"{prefix}{i:03d}", native=f"ZEC-USD-PERP-{i:03d}")
        ]
        for i in range(count)
    }


class InstrumentDetailPositionsTest(unittest.TestCase):
    """The instrument-detail screen must list every contributing position."""

    def _render(self, positions: Dict[str, List[CanonicalPosition]]) -> Any:
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("detail-test",)
        wizard.open(key)
        # Enter the report, then the net-positions list, then the first
        # instrument detail — exactly the path Telegram drives.
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        screen = wizard.handle_callback(key, "sr:nd:0")
        self.assertIsNotNone(screen)
        return screen, desk, key, wizard

    # -- the 12-position limit is gone -----------------------------------

    def test_twelve_positions_are_all_shown_without_truncation(self) -> None:
        positions = _by_account(12)
        screen, desk, key, wizard = self._render(positions)
        text = screen.text
        self.assertNotIn("…and", text)
        self.assertNotIn("more", text)
        for i in range(12):
            self.assertIn(f"acct{i:03d}", text)
        self.assertIn("12", text)

    def test_twenty_seven_positions_are_all_shown_across_pages(self) -> None:
        positions = _by_account(27)
        screen, desk, key, wizard = self._render(positions)
        seen = self._collect_all_positions(screen, desk, key, wizard)
        self.assertEqual(len(seen), 27, "not every contributing position was shown")
        self.assertEqual(len(set(seen)), 27, "a position was shown twice")

    def test_fifty_positions_are_all_shown_across_pages(self) -> None:
        positions = _by_account(50)
        screen, desk, key, wizard = self._render(positions)
        seen = self._collect_all_positions(screen, desk, key, wizard)
        self.assertEqual(len(seen), 50)
        self.assertEqual(len(set(seen)), 50)

    def test_one_hundred_positions_are_all_shown_across_pages(self) -> None:
        positions = _by_account(100)
        screen, desk, key, wizard = self._render(positions)
        seen = self._collect_all_positions(screen, desk, key, wizard)
        self.assertEqual(len(seen), 100)
        self.assertEqual(len(set(seen)), 100)

    # -- helpers ----------------------------------------------------------

    def _collect_all_positions(
        self,
        screen: Any,
        desk: Desk,
        key: Any,
        wizard: TradeWizard,
    ) -> List[str]:
        """Walk every page and collect the account labels that were shown."""
        seen: List[str] = []
        current = screen
        for _ in range(200):
            seen.extend(self._accounts_in(current.text))
            nxt = self._callback(current, "next")
            if nxt is None:
                break
            current = wizard.handle_callback(key, nxt)
        return seen

    @staticmethod
    def _accounts_in(text: str) -> List[str]:
        out: List[str] = []
        for line in text.split("\n"):
            if line.startswith("• ") and "acct" in line:
                out.append(line)
        return out

    @staticmethod
    def _callback(screen: Any, kind: str) -> Optional[str]:
        for row in screen.buttons:
            for button in row:
                data = str(button.get("callback_data", ""))
                label = str(button.get("text", ""))
                if kind == "next" and ("Next" in label or "▶" in label):
                    return data
        return None


class InstrumentDetailOrderingTest(unittest.TestCase):
    """Positions must be sorted by exchange, then account."""

    def _render(self, positions: Dict[str, List[CanonicalPosition]]) -> Any:
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("order-test",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        return wizard.handle_callback(key, "sr:nd:0")

    def test_positions_are_sorted_by_exchange_then_account(self) -> None:
        positions = {
            "zeta/b2": [_position("zeta", "b2")],
            "alpha/z9": [_position("alpha", "z9")],
            "alpha/a1": [_position("alpha", "a1")],
            "mid/m5": [_position("mid", "m5")],
            "alpha/m3": [_position("alpha", "m3")],
        }
        screen = self._render(positions)
        order = [
            line for line in screen.text.split("\n")
            if line.startswith("• ") and "/" in line
        ]
        self.assertTrue(order, "no positions were rendered")
        # Extract the (exchange, account) pairs in render order.
        pairs = []
        for line in order:
            head = line[2:].split(":")[0].strip()
            exchange, _, account = head.partition("/")
            pairs.append((exchange, account))
        self.assertEqual(
            pairs,
            sorted(pairs),
            "positions are not sorted by exchange then account",
        )


class InstrumentDetailContentTest(unittest.TestCase):
    """Each position line must carry the required fields."""

    def test_each_position_shows_exchange_account_native_symbol_side_size_and_pnl(self) -> None:
        positions = {
            "bulk/alpha": [
                _position("bulk", "alpha", side="sell", symbol="ZEC",
                          size="2.5", pnl="-3.75", native="ZEC-USD.P"),
            ],
        }
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("content-test",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        screen = wizard.handle_callback(key, "sr:nd:0")

        line = next(
            l for l in screen.text.split("\n")
            if l.startswith("• ") and "alpha" in l
        )
        self.assertIn("bulk/alpha", line)
        self.assertIn("ZEC-USD.P", line)
        self.assertIn("sell", line.lower())
        self.assertIn("2.5", line)
        self.assertIn("3.75", line)
        self.assertIn("USDC", line)

    def test_the_total_number_of_contributing_positions_is_displayed(self) -> None:
        positions = _by_account(27)
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("total-test",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        screen = wizard.handle_callback(key, "sr:nd:0")
        self.assertIn("27", screen.text)


class InstrumentDetailLengthTest(unittest.TestCase):
    """Every rendered page must fit inside Telegram's message limit."""

    def _render(self, positions: Dict[str, List[CanonicalPosition]]) -> Any:
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("len-test",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        return wizard.handle_callback(key, "sr:nd:0")

    def test_every_page_stays_within_the_telegram_limit(self) -> None:
        for count in (12, 27, 50, 100):
            with self.subTest(count=count):
                positions = _by_account(count)
                desk = Desk(positions)
                wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
                key = ("len-test",)
                wizard.open(key)
                wizard.handle_callback(key, "summative_report")
                wizard.handle_callback(key, "sr:n")
                screen = wizard.handle_callback(key, "sr:nd:0")

                pages = 0
                current = screen
                while pages < 300:
                    pages += 1
                    self.assertLessEqual(
                        len(current.text),
                        TELEGRAM_MAX,
                        f"page {pages} exceeds Telegram's {TELEGRAM_MAX}-char limit "
                        f"({len(current.text)} chars) with {count} positions",
                    )
                    nxt = None
                    for row in current.buttons:
                        for button in row:
                            label = str(button.get("text", ""))
                            if "Next" in label or "▶" in label:
                                nxt = str(button.get("callback_data", ""))
                    if nxt is None:
                        break
                    current = wizard.handle_callback(key, nxt)
                self.assertGreater(pages, 0)


class InstrumentDetailSnapshotReuseTest(unittest.TestCase):
    """Paging must not re-fetch the snapshot."""

    def test_paging_does_not_refetch_the_snapshot(self) -> None:
        positions = _by_account(100)
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("reuse-test",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        screen = wizard.handle_callback(key, "sr:nd:0")

        reads_before = len(
            [c for c in desk.calls if c.get("operation") in
             {"balance", "positions_orders"}]
        )
        pages = 0
        current = screen
        while pages < 300:
            pages += 1
            nxt = None
            for row in current.buttons:
                for button in row:
                    label = str(button.get("text", ""))
                    if "Next" in label or "▶" in label:
                        nxt = str(button.get("callback_data", ""))
            if nxt is None:
                break
            current = wizard.handle_callback(key, nxt)
        reads_after = len(
            [c for c in desk.calls if c.get("operation") in
             {"balance", "positions_orders"}]
        )
        self.assertEqual(
            reads_after, reads_before,
            "paging re-fetched the report snapshot",
        )


class InstrumentDetailButtonsTest(unittest.TestCase):
    """The protection buttons and navigation must survive the change."""

    def test_the_protection_and_navigation_buttons_are_preserved(self) -> None:
        positions = _by_account(27)
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("buttons-test",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        screen = wizard.handle_callback(key, "sr:nd:0")

        labels = [b.get("text") for row in screen.buttons for b in row]
        for expected in ("Set TP", "Set SL", "Remove TP", "Remove SL",
                         "Close 50%", "Close 100%"):
            self.assertIn(expected, labels)
        self.assertIn("🏠 Home", labels)
        self.assertIn("🔄 Refresh", labels)


class SymbolSideDetailTest(unittest.TestCase):
    """The Positions-by-Symbol detail must also list every contributor."""

    def _render(self, positions: Dict[str, List[CanonicalPosition]]):
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("symbol-detail",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:p")
        screen = wizard.handle_callback(key, "sr:d:0")
        self.assertIsNotNone(screen)
        return screen, desk, key, wizard

    def test_every_contributor_is_listed_without_truncation(self) -> None:
        positions = _by_account(27)
        screen, desk, key, wizard = self._render(positions)
        self.assertNotIn("…and", screen.text)
        seen = []
        current = screen
        for _ in range(200):
            seen.extend(l for l in current.text.split("\n")
                       if l.startswith("• ") and "acct" in l)
            nxt = None
            for row in current.buttons:
                for b in row:
                    if "Next" in str(b.get("text", "")):
                        nxt = str(b.get("callback_data", ""))
            if nxt is None:
                break
            current = wizard.handle_callback(key, nxt)
        self.assertEqual(len(seen), 27)
        self.assertEqual(len(set(seen)), 27)

    def test_the_aggregated_volume_and_pnl_are_preserved(self) -> None:
        positions = _by_account(27)
        screen, desk, key, wizard = self._render(positions)
        self.assertIn("Aggregated volume:", screen.text)
        self.assertIn("Aggregated floating PnL", screen.text)
        # 27 positions of size 1 aggregate to 27.
        self.assertIn("27", screen.text)

    def test_the_total_contributor_count_is_displayed(self) -> None:
        positions = _by_account(27)
        screen, desk, key, wizard = self._render(positions)
        self.assertIn("27 total", screen.text)

    def test_pages_stay_within_the_telegram_limit(self) -> None:
        positions = _by_account(100)
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("symbol-len",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:p")
        current = wizard.handle_callback(key, "sr:d:0")
        pages = 0
        while pages < 300:
            pages += 1
            self.assertLessEqual(len(current.text), TELEGRAM_MAX)
            nxt = None
            for row in current.buttons:
                for b in row:
                    if "Next" in str(b.get("text", "")):
                        nxt = str(b.get("callback_data", ""))
            if nxt is None:
                break
            current = wizard.handle_callback(key, nxt)
        self.assertGreater(pages, 1)


class PathologicalRowTest(unittest.TestCase):
    """A single oversized row must still be delivered, within the limit."""

    def test_an_oversized_row_is_shortened_not_dropped(self) -> None:
        positions = {"bulk/a": [_position("bulk", "a", native="X" * 5000)]}
        desk = Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("pathological",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        screen = wizard.handle_callback(key, "sr:nd:0")

        seen = []
        current = screen
        for _ in range(50):
            seen.extend(l for l in current.text.split("\n")
                       if l.startswith("• ") and "bulk/a" in l)
            nxt = None
            for row in current.buttons:
                for b in row:
                    if "Next" in str(b.get("text", "")):
                        nxt = str(b.get("callback_data", ""))
            if nxt is None:
                break
            current = wizard.handle_callback(key, nxt)
            self.assertLessEqual(len(current.text), TELEGRAM_MAX)
        self.assertTrue(seen, "the oversized position was dropped")
        self.assertLessEqual(len(screen.text), TELEGRAM_MAX)


class PageIndicatorTest(unittest.TestCase):
    """The page indicator must stay on the page, not navigate away.

    It used to reuse the "sr:nd" callback, which is the instrument-detail
    route, so pressing it navigated back to the Net Positions list.
    """

    def _paged(self, count: int = 100):
        desk = Desk(_by_account(count))
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("indicator",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        return wizard.handle_callback(key, "sr:nd:0"), desk, key, wizard

    def test_the_page_indicator_keeps_the_detail_screen(self) -> None:
        screen, desk, key, wizard = self._paged()
        indicator = None
        for row in screen.buttons:
            for b in row:
                if "/" in str(b.get("text", "")) and "Next" not in str(b.get("text", "")):
                    indicator = str(b.get("callback_data", ""))
        self.assertIsNotNone(indicator, "no page indicator was rendered")
        self.assertNotEqual(
            indicator, "sr:nd",
            "the page indicator reuses the instrument-detail route",
        )
        after = wizard.handle_callback(key, indicator)
        self.assertIn("Open positions", after.text)
        self.assertEqual(after.text, screen.text)

    def test_the_symbol_side_page_indicator_keeps_the_detail_screen(self) -> None:
        desk = Desk(_by_account(100))
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("indicator2",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:p")
        screen = wizard.handle_callback(key, "sr:d:0")
        indicator = None
        for row in screen.buttons:
            for b in row:
                if "/" in str(b.get("text", "")) and "Next" not in str(b.get("text", "")):
                    indicator = str(b.get("callback_data", ""))
        self.assertIsNotNone(indicator)
        self.assertNotEqual(indicator, "sr:d")
        after = wizard.handle_callback(key, indicator)
        self.assertIn("Contributing open positions", after.text)


class PageHeaderRepeatsTheTotalTest(unittest.TestCase):
    """Every page must state the FULL total, not just page 1.

    The count line was part of the paginated body, so page 2 onwards lost it.
    """

    def test_the_total_appears_on_every_page(self) -> None:
        desk = Desk(_by_account(100))
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("total-every-page",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:n")
        screen = wizard.handle_callback(key, "sr:nd:0")

        pages = 0
        current = screen
        while pages < 50:
            pages += 1
            self.assertIn(
                "Open positions (100 total)",
                current.text,
                "page %d does not state the total" % pages,
            )
            nxt = None
            for row in current.buttons:
                for b in row:
                    if "Next" in str(b.get("text", "")):
                        nxt = str(b.get("callback_data", ""))
            if nxt is None:
                break
            current = wizard.handle_callback(key, nxt)
        self.assertGreater(pages, 1, "the case did not actually paginate")

    def test_the_symbol_side_total_appears_on_every_page(self) -> None:
        desk = Desk(_by_account(100))
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("total-every-page2",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:p")
        screen = wizard.handle_callback(key, "sr:d:0")

        pages = 0
        current = screen
        while pages < 50:
            pages += 1
            self.assertIn(
                "Contributing open positions (100 total)",
                current.text,
                "page %d does not state the total" % pages,
            )
            nxt = None
            for row in current.buttons:
                for b in row:
                    if "Next" in str(b.get("text", "")):
                        nxt = str(b.get("callback_data", ""))
            if nxt is None:
                break
            current = wizard.handle_callback(key, nxt)
        self.assertGreater(pages, 1)


if __name__ == "__main__":  # pragma: no cover




    unittest.main()
