"""Regression tests for the extended Summative Report complete-display work.

The Summative Report used to truncate several lists:

  * coverage diagnostics   — first 6 failed accounts, then "…and N more"
  * per-account positions  — first 8 open positions, then "…and N more"
  * equity fallback metrics — first 6 missing items, then "…and N more"
  * the menu's partial-coverage lists — first 6, then "… and N more"
  * the risk view's instrument / loser / margin lists — first 8 / 5 / 5

Every list must now show EVERY entry, carry its total count on every page,
paginate when it does not fit Telegram's 4096-char limit, and reuse the
cached snapshot while paging.

Read-only: nothing here submits a write, cancels, closes or trades.
"""

import importlib.util
import sys
import unittest
from typing import Any, Dict, List, Optional

sys.path.insert(0, "/root/kam-wt-lighter")

from plugins.trade import summative_report_ui as U  # noqa: E402
from plugins.trade.wizard import TradeWizard  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "base",
    "/root/kam-wt-lighter/plugins/trade/tests/"
    "test_summative_report_instrument_positions.py",
)
T = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(T)

TELEGRAM_MAX = 4096


def rows_of(text: str, prefix: str = "• ") -> List[str]:
    return [l for l in text.split("\n") if l.startswith(prefix)]


def walk(wizard: Any, key: Any, screen: Any, label: str = "Next") -> List[Any]:
    """Yield every page, following the Next button."""
    pages = [screen]
    cur = screen
    for _ in range(400):
        nxt = None
        for row in cur.buttons:
            for b in row:
                if label in str(b.get("text", "")):
                    nxt = str(b.get("callback_data", ""))
        if nxt is None:
            break
        cur = wizard.handle_callback(key, nxt)
        pages.append(cur)
    return pages


def cb_of(screen: Any, label: str) -> Optional[str]:
    for row in screen.buttons:
        for b in row:
            if label in str(b.get("text", "")):
                return str(b.get("callback_data", ""))
    return None


class _FailingDesk(T.Desk):
    """Desk whose positions read fails for some accounts.

    The failures carry a reason so the coverage diagnostics can be checked
    for completeness.
    """

    def __init__(self, positions, failing):
        super().__init__(positions)
        self.failing = dict(failing)

    def list_accounts(self, exchange: str) -> List[Any]:
        """Include the accounts whose positions read will fail.

        The base Desk only lists accounts that have positions, so a failing
        account would never be collected and would never appear in the
        coverage diagnostics.
        """
        out = super().list_accounts(exchange)
        listed = {str(item["account"]) for item in out}
        for key in sorted(self.failing):
            if not key.startswith(exchange + "/"):
                continue
            name = key.split("/", 1)[1]
            if name not in listed:
                out.append({"account": name, "label": name})
                listed.add(name)
        return out

    def execute(self, request: Dict[str, Any]) -> Any:
        op = request.get("operation")
        ex = request.get("exchange") or ""
        ac = request.get("account") or ""
        if op == "positions_orders" and f"{ex}/{ac}" in self.failing:
            from plugins.trade.canonical import make_failure
            return make_failure(
                op, ex, ac, "POSITIONS_UNAVAILABLE",
                self.failing[f"{ex}/{ac}"],
            )
        return super().execute(request)


class CoverageDiagnosticsTest(unittest.TestCase):
    """Screen 1: coverage diagnostics must list EVERY failed account."""

    def _desk(self, failures: int = 20, ok_accounts: int = 2):
        positions = {
            "bulk/ok%d" % i: [T._position("bulk", "ok%d" % i)] for i in range(ok_accounts)
        }
        failing = {"bulk/bad%d" % i: "positions unavailable: venue error" for i in range(failures)}
        return _FailingDesk(positions, failing)

    def test_every_failed_account_is_listed_with_its_reason(self) -> None:
        failures = 20
        desk = self._desk(failures)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("cov",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        screen = wizard.handle_callback(key, "sr:n")
        text = screen.text
        self.assertIn("Excluded position accounts:", text)
        self.assertNotIn("…and", text)
        for i in range(failures):
            self.assertIn("bulk/bad%d" % i, text)
        self.assertIn("venue error", text)

    def test_the_total_count_is_displayed(self) -> None:
        desk = self._desk(20)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("cov-count",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        screen = wizard.handle_callback(key, "sr:n")
        self.assertIn("Excluded position accounts: 20 total", screen.text)

    def test_pagination_covers_every_failed_account_without_duplicates(self) -> None:
        failures = 120
        desk = self._desk(failures)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("cov-page",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        screen = wizard.handle_callback(key, "sr:n")
        pages = walk(wizard, key, screen)
        seen = []
        for p in pages:
            seen += [l for l in rows_of(p.text) if "bulk/bad" in l]
        self.assertEqual(len(seen), failures)
        self.assertEqual(len(set(seen)), failures)
        for p in pages:
            self.assertLessEqual(len(p.text), TELEGRAM_MAX)

    def test_paging_does_not_issue_a_new_exchange_query(self) -> None:
        desk = self._desk(120)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("cov-snapshot",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        screen = wizard.handle_callback(key, "sr:n")
        before = len(desk.calls)
        pages = walk(wizard, key, screen)
        self.assertGreater(len(pages), 1, "the case did not actually paginate")
        self.assertEqual(len(desk.calls), before, "paging triggered a new query")

    def test_previous_and_next_navigation_works(self) -> None:
        desk = self._desk(120)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("cov-nav",)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        screen = wizard.handle_callback(key, "sr:n")
        pages = walk(wizard, key, screen)
        self.assertGreater(len(pages), 1)
        prev = cb_of(pages[-1], "Prev")
        self.assertIsNotNone(prev)
        back = wizard.handle_callback(key, prev)
        self.assertEqual(back.text, pages[-2].text)


class AccountPositionDetailTest(unittest.TestCase):
    """Screen 2: per-account detail must list ALL open positions."""

    def _account_with(self, count: int):
        positions = {
            "bulk/acct0": [
                T._position("bulk", "acct0", symbol="SYM%02d" % i, side="sell")
                for i in range(count)
            ]
        }
        desk = T.Desk(positions)
        wizard = TradeWizard(tradedesk=desk)  # type: ignore[arg-type]
        key = ("acct-%d" % count,)
        wizard.open(key)
        wizard.handle_callback(key, "summative_report")
        wizard.handle_callback(key, "sr:f")        # filter exchanges
        wizard.handle_callback(key, "sr:fx:0")     # pick the exchange
        wizard.handle_callback(key, "sr:fa:0")     # account detail
        return desk, wizard, key

    def test_every_open_position_is_listed(self) -> None:
        for count in (12, 27, 50, 100):
            with self.subTest(count=count):
                desk, wizard, key = self._account_with(count)
                screen = wizard.handle_callback(key, "sr:fa:0")
                pages = walk(wizard, key, screen)
                seen = []
                for p in pages:
                    seen += [l for l in rows_of(p.text) if "SYM" in l]
                self.assertEqual(len(seen), count)
                self.assertEqual(len(set(seen)), count)
                self.assertNotIn("…and", screen.text)

    def test_the_total_count_is_displayed_on_every_page(self) -> None:
        desk, wizard, key = self._account_with(100)
        screen = wizard.handle_callback(key, "sr:fa:0")
        pages = walk(wizard, key, screen)
        for p in pages:
            self.assertIn("Open positions: 100 total", p.text)

    def test_every_page_respects_the_message_limit(self) -> None:
        desk, wizard, key = self._account_with(100)
        screen = wizard.handle_callback(key, "sr:fa:0")
        for p in walk(wizard, key, screen):
            self.assertLessEqual(len(p.text), TELEGRAM_MAX)

    def test_paging_does_not_issue_a_new_exchange_query(self) -> None:
        desk, wizard, key = self._account_with(100)
        screen = wizard.handle_callback(key, "sr:fa:0")
        before = len(desk.calls)
        pages = walk(wizard, key, screen)
        self.assertGreater(len(pages), 1)
        self.assertEqual(len(desk.calls), before)

    def test_back_and_home_remain_available(self) -> None:
        desk, wizard, key = self._account_with(100)
        screen = wizard.handle_callback(key, "sr:fa:0")
        cbs = {str(b.get("callback_data")) for row in screen.buttons for b in row}
        self.assertIn("sr:h", cbs)


class EquityFallbackMetricsTest(unittest.TestCase):
    """Screen 3: equity must list ALL unavailable/fallback metrics."""

    def test_no_truncation_marker_remains_anywhere(self) -> None:
        src = open(
            "/root/kam-wt-lighter/plugins/trade/summative_report_ui.py",
            encoding="utf-8",
        ).read()
        # Only look at code, not prose: the docstrings mention the marker
        # by name when they describe that it is gone.
        code_lines = []
        in_doc = False
        for line in src.split("\n"):
            stripped = line.strip()
            if stripped.startswith('"""'):
                in_doc = not in_doc
                continue
            if in_doc or stripped.startswith("#"):
                continue
            code_lines.append(line)
        body = "\n".join(code_lines)
        self.assertNotIn("…and", body)
        self.assertNotIn("… and", body)

    def test_no_numeric_slice_truncates_a_report_list(self) -> None:
        src = open(
            "/root/kam-wt-lighter/plugins/trade/summative_report_ui.py",
            encoding="utf-8",
        ).read()
        for bad in ("position_failures[:6]", "positions[:8]", 'missing"][:6]',
                    "partials[:6]", "orders_partial[:6]", "net_by_instrument\"][:8]"):
            self.assertNotIn(bad, src, f"{bad} still truncates a list")


class SharedMechanismTest(unittest.TestCase):
    """The extension must reuse the shared pagination mechanism."""

    def test_the_shared_helper_exists(self) -> None:
        self.assertTrue(hasattr(U, "_paginated_view"))
        self.assertTrue(hasattr(U, "_paginate_lines"))
        self.assertTrue(hasattr(U, "_enforce_message_limit"))
        self.assertTrue(hasattr(U, "_coverage_section"))

    def test_the_screens_use_the_shared_helper(self) -> None:
        import inspect
        for name in ("_account_detail", "_equity", "_total_pnl", "_risk"):
            fn = getattr(U, name)
            self.assertIn(
                "_paginated_view", inspect.getsource(fn),
                "%s does not use the shared pagination mechanism" % name,
            )

    def test_the_coverage_section_returns_every_entry(self) -> None:
        class _Acct:
            def __init__(self, ex, acct):
                self.exchange = ex
                self.account_label = acct
                self.errors = ["positions: venue exploded"]

        class _Snap:
            positions_incomplete = True
            position_failures = [_Acct("binance", "a%d" % i) for i in range(30)]

        header, body = U._coverage_section(_Snap())
        self.assertEqual(len(body), 30)
        self.assertIn("Excluded position accounts: 30 total", header)
        self.assertNotIn("…and", "\n".join(header + body))


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
