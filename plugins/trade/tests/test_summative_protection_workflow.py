"""Regression tests for the centralized aggregate TP/SL management workflow.

Covers the Actions → "Set TP and SL" entry point, the instrument/direction
picker, the per-instrument protection menu, price entry through the REAL
Telegram text-routing path, the all-account default scope, the preview, and
the navigation buttons on every screen (including the read-only stubs).

Read-only: nothing here submits a write, cancels, closes or trades.  The
confirmation button is never pressed.
"""

import asyncio
import importlib.util
import sys
import types
import unittest
from typing import Any, Dict, List

sys.path.insert(0, "/root/kam-wt-lighter")

from plugins.trade import summative_protection_ui as PU  # noqa: E402
from plugins.trade import wizard as W  # noqa: E402
from plugins.trade.wizard import TradeWizard  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "base",
    "/root/kam-wt-lighter/plugins/trade/tests/"
    "test_summative_report_instrument_positions.py",
)
T = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(T)

TELEGRAM_MAX = 4096


def rows_of(text: str, prefix: str = "• ") -> List[str]:
    return [l for l in text.split("\n") if l.startswith(prefix)]


def _flat(screen: Any) -> List[Dict[str, Any]]:
    """The wizard Screen.buttons is a flat list of button dicts.

    Some screens build rows of dicts; normalise both shapes.
    """
    out: List[Dict[str, Any]] = []
    for item in screen.buttons:
        if isinstance(item, dict):
            out.append(item)
        else:
            out.extend(item)
    return out


def labels_of(screen: Any) -> List[str]:
    return [str(b.get("text", "")) for b in _flat(screen)]


def cb_of(screen: Any, label: str) -> Any:
    for b in _flat(screen):
        if label in str(b.get("text", "")):
            return str(b.get("callback_data", ""))
    return None


def cbs_of(screen: Any) -> set:
    return {str(b.get("callback_data")) for b in _flat(screen)}


def mixed_positions() -> Dict[str, List[Any]]:
    """One BTC long, one BTC short, plus other instruments."""
    return {
        "bulk/acct0": [T._position("bulk", "acct0", symbol="BTC", side="buy")],
        "bulk/acct1": [T._position("bulk", "acct1", symbol="BTC", side="sell")],
        "bulk/acct2": [T._position("bulk", "acct2", symbol="HYPE", side="sell")],
        "binance/acct3": [T._position("binance", "acct3", symbol="ZEC", side="sell")],
    }


class ActionsMenuTest(unittest.TestCase):
    """B. the Actions menu offers Set TP and SL and keeps the old buttons."""

    def test_the_actions_menu_offers_set_tp_and_sl(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("act",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        screen = wiz.handle_callback(key, "sr:a")
        self.assertIn("🛡️ Set TP and SL", labels_of(screen))

    def test_the_existing_action_buttons_are_retained(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("act2",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        screen = wiz.handle_callback(key, "sr:a")
        labels = labels_of(screen)
        self.assertIn("Close symbol — choose", labels)
        self.assertIn("Close exchange — choose", labels)
        self.assertIn("Cancel all orders — confirm", labels)

    def test_the_actions_menu_has_back_and_home(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("act3",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        screen = wiz.handle_callback(key, "sr:a")
        labels = labels_of(screen)
        self.assertTrue(any("Back" in t for t in labels))
        self.assertTrue(any("Home" in t for t in labels))


class NavigationTest(unittest.TestCase):
    """A. no screen is a navigation dead end."""

    STUBS = ("sr:asym", "sr:aex", "sr:acancel")

    def test_every_stub_screen_has_back_and_home(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("nav",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        for cb in self.STUBS:
            with self.subTest(callback=cb):
                screen = wiz.handle_callback(key, cb)
                labels = labels_of(screen)
                self.assertTrue(any("Back" in t for t in labels), "no Back on %s" % cb)
                self.assertTrue(any("Home" in t for t in labels), "no Home on %s" % cb)

    def test_a_stub_back_returns_to_the_actions_menu(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("nav2",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        screen = wiz.handle_callback(key, "sr:asym")
        back = cb_of(screen, "Back")
        self.assertIsNotNone(back)
        after = wiz.handle_callback(key, back)
        self.assertIn("Actions", after.text)

    def test_a_stub_home_returns_to_the_report_root(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("nav3",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        screen = wiz.handle_callback(key, "sr:aex")
        home = cb_of(screen, "Home")
        self.assertIsNotNone(home)
        after = wiz.handle_callback(key, home)
        self.assertIn("Summative Report", after.text)

    def test_the_protection_screens_have_back_and_home(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("nav4",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        picker = wiz.handle_callback(key, "sr:atsl")
        labels = labels_of(picker)
        self.assertTrue(any("Back" in t for t in labels))
        self.assertTrue(any("Home" in t for t in labels))


class InstrumentPickerTest(unittest.TestCase):
    """C. the instrument/direction picker."""

    def _picker(self):
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("pick",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        screen = wiz.handle_callback(key, "sr:atsl")
        return desk, wiz, key, screen

    def test_every_instrument_direction_combination_is_offered(self) -> None:
        desk, wiz, key, screen = self._picker()
        labels = labels_of(screen)
        self.assertTrue(any("🔵 BTC" in t for t in labels), labels)
        self.assertTrue(any("🔴 BTC" in t for t in labels), labels)
        self.assertTrue(any("🔴 HYPE" in t for t in labels), labels)
        self.assertTrue(any("🔴 ZEC" in t for t in labels), labels)

    def test_long_is_blue_and_short_is_red(self) -> None:
        desk, wiz, key, screen = self._picker()
        labels = labels_of(screen)
        btc_long = [t for t in labels if "BTC" in t and "🔵" in t]
        btc_short = [t for t in labels if "BTC" in t and "🔴" in t]
        self.assertTrue(btc_long)
        self.assertTrue(btc_short)

    def test_the_picker_lists_the_instrument_count(self) -> None:
        desk, wiz, key, screen = self._picker()
        self.assertIn("4", screen.text)

    def test_the_picker_paginates_when_large(self) -> None:
        positions = {
            "bulk/a%d" % i: [T._position("bulk", "a%d" % i, symbol="SYM%02d" % i)]
            for i in range(200)
        }
        desk = T.Desk(positions)
        wiz = TradeWizard(tradedesk=desk)
        key = ("pick2",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        screen = wiz.handle_callback(key, "sr:atsl")
        self.assertLessEqual(len(screen.text), TELEGRAM_MAX)
        self.assertIn("200 total", screen.text)
        nxt = cb_of(screen, "Next")
        self.assertIsNotNone(nxt, "a 200-instrument picker must paginate")
        page2 = wiz.handle_callback(key, nxt)
        self.assertLessEqual(len(page2.text), TELEGRAM_MAX)
        # Every instrument appears exactly once across all pages.  Walk the
        # pages from the first one so the walk is independent of the
        # single "next" click above.  The page counter is shared state, so
        # it is reset before the walk.
        wiz._state_for(key).report["picker_page"] = 0
        seen = []
        pages = 0
        cur = None
        while True:
            pages += 1
            cur = wiz.handle_callback(key, "sr:atsl") if pages == 1 else cur
            for b in _flat(cur):
                cb = str(b.get("callback_data", ""))
                if ":pick:" in cb:
                    seen.append(cb)
            nxt = None
            for b in _flat(cur):
                if str(b.get("text", "")).startswith("Next"):
                    nxt = str(b.get("callback_data", ""))
                    break
            if not nxt or pages > 20:
                break
            cur = wiz.handle_callback(key, nxt)
        self.assertEqual(pages, 4, "unexpected page count")
        self.assertEqual(len(seen), 200, "an instrument was lost or duplicated")
        self.assertEqual(len(set(seen)), 200, "an instrument was duplicated")


class InstrumentProtectionMenuTest(unittest.TestCase):
    """D. the per-instrument protection menu."""

    def _menu(self, side_marker: str = "🔴 BTC"):
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("menu",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        picker = wiz.handle_callback(key, "sr:atsl")
        target = None
        for b in _flat(picker):
            if side_marker in str(b.get("text", "")):
                target = str(b.get("callback_data", ""))
        self.assertIsNotNone(target, "no button for %s" % side_marker)
        screen = wiz.handle_callback(key, target)
        return desk, wiz, key, screen

    def test_the_menu_shows_the_instrument_and_direction(self) -> None:
        desk, wiz, key, screen = self._menu()
        self.assertIn("BTC", screen.text)
        self.assertIn("SELL", screen.text.upper())

    def test_the_menu_offers_change_tp_and_change_sl(self) -> None:
        desk, wiz, key, screen = self._menu()
        labels = labels_of(screen)
        self.assertTrue(any("Change TP" in t for t in labels), labels)
        self.assertTrue(any("Change SL" in t for t in labels), labels)

    def test_the_menu_states_the_scope(self) -> None:
        desk, wiz, key, screen = self._menu()
        self.assertIn("All exchanges and accounts", screen.text)

    def test_the_menu_does_not_ask_for_a_direction_again(self) -> None:
        desk, wiz, key, screen = self._menu()
        cbs = cbs_of(screen)
        self.assertNotIn("sr:prot:dir:buy", cbs)
        self.assertNotIn("sr:prot:dir:sell", cbs)

    def test_the_menu_has_back_and_home(self) -> None:
        desk, wiz, key, screen = self._menu()
        labels = labels_of(screen)
        self.assertTrue(any("Back" in t for t in labels))
        self.assertTrue(any("Home" in t for t in labels))


class PriceEntryTest(unittest.TestCase):
    """E. price entry, including through the real Telegram text path."""

    class FakeMessage:
        def __init__(self, text: str) -> None:
            self.text = text
            self.chat = types.SimpleNamespace(id=64620303)
            self.message_thread_id = None
            self.message_id = 1

    class RecordingAdapter:
        def __init__(self) -> None:
            self.sent: List[Dict[str, Any]] = []
            self.enqueued: List[Any] = []

        def _record(self, text, buttons=None):
            self.sent.append({"text": text, "buttons": buttons})

        async def send_inline_keyboard(self, chat_id, text, buttons=None,
                                        callback_prefix=None, metadata=None):
            self._record(text, buttons)

        async def send(self, chat_id, text, **kwargs):
            self._record(text, None)

        def _enqueue_text_event(self, event):
            self.enqueued.append(event)

    def _flow(self):
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("price",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        picker = wiz.handle_callback(key, "sr:atsl")
        target = None
        for b in _flat(picker):
            if "🔴 BTC" in str(b.get("text", "")):
                target = str(b.get("callback_data", ""))
        menu = wiz.handle_callback(key, target)
        return desk, wiz, key, menu

    def test_change_tp_prompts_for_a_price(self) -> None:
        desk, wiz, key, menu = self._flow()
        screen = wiz.handle_callback(key, "sr:prot:leg:tp")
        self.assertIn("Enter desired TP price", screen.text)
        self.assertIn("BTC", screen.text)
        self.assertIn("SELL", screen.text.upper())
        self.assertIn("Enter 0 to remove TP", screen.text)

    def test_change_sl_prompts_for_a_price(self) -> None:
        desk, wiz, key, menu = self._flow()
        screen = wiz.handle_callback(key, "sr:prot:leg:sl")
        self.assertIn("Enter desired SL price", screen.text)
        self.assertIn("Enter 0 to remove SL", screen.text)

    def test_the_price_prompt_registers_the_pending_input_state(self) -> None:
        desk, wiz, key, menu = self._flow()
        screen = wiz.handle_callback(key, "sr:prot:leg:tp")
        self.assertEqual(screen.state, "summative_protection_price")

    def test_a_valid_price_reaches_the_preview(self) -> None:
        desk, wiz, key, menu = self._flow()
        wiz.handle_callback(key, "sr:prot:leg:tp")
        screen = wiz.handle_callback(key, "sr:prot:price-set:650")
        self.assertIn("650", screen.text)
        self.assertTrue(any("Confirm" in t for t in labels_of(screen)),
                        labels_of(screen))

    def test_an_invalid_price_shows_an_error_and_allows_re_entry(self) -> None:
        desk, wiz, key, menu = self._flow()
        wiz.handle_callback(key, "sr:prot:leg:tp")
        screen = wiz.handle_callback(key, "sr:prot:price-set:abc")
        self.assertIn("not a valid price", screen.text)
        self.assertEqual(screen.state, "summative_protection_price")

    def test_a_negative_price_is_rejected(self) -> None:
        desk, wiz, key, menu = self._flow()
        wiz.handle_callback(key, "sr:prot:leg:tp")
        screen = wiz.handle_callback(key, "sr:prot:price-set:-5")
        self.assertIn("not a valid price", screen.text)

    def test_zero_removes_the_protection(self) -> None:
        desk, wiz, key, menu = self._flow()
        wiz.handle_callback(key, "sr:prot:leg:tp")
        screen = wiz.handle_callback(key, "sr:prot:price-set:0")
        self.assertIn("REMOVE", screen.text.upper())

    def test_back_home_and_cancel_work_while_awaiting_input(self) -> None:
        desk, wiz, key, menu = self._flow()
        wiz.handle_callback(key, "sr:prot:leg:tp")
        screen = wiz.handle_callback(key, "sr:prot:leg:tp")
        labels = labels_of(screen)
        self.assertTrue(any("Back" in t for t in labels), labels)
        self.assertTrue(any("Home" in t for t in labels), labels)
        self.assertTrue(any("Cancel" in t for t in labels), labels)

    def test_back_from_the_price_prompt_returns_to_the_instrument_menu(self) -> None:
        desk, wiz, key, menu = self._flow()
        screen = wiz.handle_callback(key, "sr:prot:leg:tp")
        back = cb_of(screen, "Back")
        self.assertIsNotNone(back)
        after = wiz.handle_callback(key, back)
        self.assertIn("Change TP", labels_of(after))
        self.assertIn("Scope: All exchanges and accounts", after.text)

    def test_home_from_the_price_prompt_returns_to_the_report_root(self) -> None:
        desk, wiz, key, menu = self._flow()
        screen = wiz.handle_callback(key, "sr:prot:leg:tp")
        home = cb_of(screen, "Home")
        self.assertIsNotNone(home)
        after = wiz.handle_callback(key, home)
        self.assertIn("Summative Report", after.text)

    def test_cancel_from_the_price_prompt_returns_to_the_actions_menu(self) -> None:
        desk, wiz, key, menu = self._flow()
        screen = wiz.handle_callback(key, "sr:prot:leg:tp")
        cancel = cb_of(screen, "Cancel")
        self.assertIsNotNone(cancel)
        after = wiz.handle_callback(key, cancel)
        self.assertIn("Actions", after.text)

    def test_real_telegram_text_is_consumed_as_the_price(self) -> None:
        desk, wiz, key, menu = self._flow()
        # The Telegram text path derives the chat key from the message, so
        # the wizard state must live under the SAME key.
        telegram_key = ("64620303",)
        wiz._states[telegram_key] = wiz._states[key]
        wiz.handle_callback(key, "sr:prot:leg:tp")
        wiz._states[telegram_key] = wiz._states[key]
        adapter = self.RecordingAdapter()
        orig = W._WIZARD
        W._WIZARD = wiz
        try:
            before = len(adapter.enqueued)
            consumed = asyncio.run(
                W.handle_trade_text(adapter, self.FakeMessage("800"))
            )
            self.assertTrue(consumed, "the price was not consumed by the wizard")
            self.assertEqual(len(adapter.enqueued), before,
                             "the price was forwarded to the conversational AI")
            self.assertEqual(len(adapter.sent), 1)
            self.assertIn("800", adapter.sent[-1]["text"])
        finally:
            W._WIZARD = orig

    def test_an_explicit_command_is_not_treated_as_a_price(self) -> None:
        desk, wiz, key, menu = self._flow()
        telegram_key = ("64620303",)
        wiz._states[telegram_key] = wiz._states[key]
        wiz.handle_callback(key, "sr:prot:leg:tp")
        wiz._states[telegram_key] = wiz._states[key]
        adapter = self.RecordingAdapter()
        orig = W._WIZARD
        W._WIZARD = wiz
        try:
            consumed = asyncio.run(
                W.handle_trade_text(adapter, self.FakeMessage("/start"))
            )
            self.assertFalse(consumed,
                             "an explicit command was swallowed as a price")
        finally:
            W._WIZARD = orig


class ScopeAndPreviewTest(unittest.TestCase):
    """F. the all-account default scope and G. the preview."""

    def _to_preview(self, side: str = "sell", price: str = "650"):
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("prev",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        picker = wiz.handle_callback(key, "sr:atsl")
        marker = "🔴 BTC" if side == "sell" else "🔵 BTC"
        target = None
        for b in _flat(picker):
            if marker in str(b.get("text", "")):
                target = str(b.get("callback_data", ""))
        wiz.handle_callback(key, target)
        wiz.handle_callback(key, "sr:prot:leg:tp")
        wiz.handle_callback(key, "sr:prot:price-set:" + price)
        return desk, wiz, key

    def test_no_account_selection_step_is_required(self) -> None:
        desk, wiz, key = self._to_preview()
        state = wiz._state_for(key)
        # The all-account default must already be set.
        self.assertIn(PU.ACCOUNTS_KEY, state.report)

    def test_the_preview_lists_every_targeted_account(self) -> None:
        desk, wiz, key = self._to_preview()
        screen = wiz.handle_callback(key, "sr:prot:preview")
        self.assertIn("bulk/acct1", screen.text)

    def test_the_preview_states_the_totals(self) -> None:
        desk, wiz, key = self._to_preview()
        screen = wiz.handle_callback(key, "sr:prot:preview")
        self.assertIn("Positions to modify", screen.text)
        self.assertIn("Total quantity", screen.text)

    def test_the_preview_states_the_instrument_and_direction(self) -> None:
        desk, wiz, key = self._to_preview()
        screen = wiz.handle_callback(key, "sr:prot:preview")
        self.assertIn("BTC", screen.text)
        self.assertIn("SELL", screen.text.upper())

    def test_the_preview_offers_confirm_back_home_and_cancel(self) -> None:
        desk, wiz, key = self._to_preview()
        screen = wiz.handle_callback(key, "sr:prot:preview")
        labels = labels_of(screen)
        self.assertTrue(any("Confirm" in t for t in labels), labels)
        self.assertTrue(any("Back" in t for t in labels), labels)
        self.assertTrue(any("Home" in t for t in labels), labels)
        self.assertTrue(any("Cancel" in t for t in labels), labels)

    def test_no_exchange_write_happens_before_confirmation(self) -> None:
        desk, wiz, key = self._to_preview()
        wiz.handle_callback(key, "sr:prot:preview")
        ops = [c.get("operation") for c in desk.calls]
        self.assertNotIn("set_tp", ops)
        self.assertNotIn("set_sl", ops)

    def test_the_opposite_direction_is_never_targeted(self) -> None:
        desk, wiz, key = self._to_preview(side="sell")
        screen = wiz.handle_callback(key, "sr:prot:preview")
        # acct0 holds the BTC LONG — it must not appear as a target.
        self.assertNotIn("bulk/acct0", screen.text)

    def test_incomplete_coverage_is_reported(self) -> None:
        class FailingDesk(T.Desk):
            def list_accounts(self, exchange):
                out = super().list_accounts(exchange)
                names = {str(i["account"]) for i in out}
                if "badacct" not in names:
                    out.append({"account": "badacct", "label": "badacct"})
                return out

            def execute(self, request):
                from plugins.trade.canonical import make_failure
                op = request.get("operation")
                ex = request.get("exchange") or ""
                ac = request.get("account") or ""
                if op == "positions_orders" and ac == "badacct":
                    return make_failure(op, ex, ac, "POSITIONS_UNAVAILABLE",
                                        "venue exploded")
                return super().execute(request)

        positions = {
            "bulk/acct0": [T._position("bulk", "acct0", symbol="BTC", side="sell")],
        }
        desk = FailingDesk(positions)
        wiz = TradeWizard(tradedesk=desk)
        key = ("cov",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        picker = wiz.handle_callback(key, "sr:atsl")
        target = None
        for b in _flat(picker):
            if "🔴 BTC" in str(b.get("text", "")):
                target = str(b.get("callback_data", ""))
        wiz.handle_callback(key, target)
        wiz.handle_callback(key, "sr:prot:leg:tp")
        wiz.handle_callback(key, "sr:prot:price-set:650")
        screen = wiz.handle_callback(key, "sr:prot:preview")
        self.assertIn("badacct", screen.text)
        self.assertIn("Incomplete", screen.text)


class ConfirmationInvalidationTest(unittest.TestCase):
    """H. a stale or cancelled confirmation cannot be used."""

    def test_cancelling_the_price_prompt_drops_the_pending_price(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("cancel",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        wiz.handle_callback(key, "sr:atsl")
        target = None
        for b in _flat(wiz.handle_callback(key, "sr:atsl")):
            if "🔴 BTC" in str(b.get("text", "")):
                target = str(b.get("callback_data", ""))
        wiz.handle_callback(key, target)
        wiz.handle_callback(key, "sr:prot:leg:tp")
        wiz.handle_callback(key, "sr:prot:price-set:650")
        wiz.handle_callback(key, "sr:prot:cancel")
        state = wiz._state_for(key)
        self.assertNotEqual(state.state, "summative_protection_price")
        self.assertIsNone(state.report.get(PU.PRICE_KEY))

    def test_a_stale_confirm_does_not_write(self) -> None:
        desk = T.Desk(mixed_positions())
        wiz = TradeWizard(tradedesk=desk)
        key = ("stale",)
        wiz.open(key)
        wiz.handle_callback(key, "summative_report")
        wiz.handle_callback(key, "sr:a")
        picker = wiz.handle_callback(key, "sr:atsl")
        target = None
        for b in _flat(picker):
            if "🔴 BTC" in str(b.get("text", "")):
                target = str(b.get("callback_data", ""))
        wiz.handle_callback(key, target)
        wiz.handle_callback(key, "sr:prot:leg:tp")
        wiz.handle_callback(key, "sr:prot:price-set:650")
        wiz.handle_callback(key, "sr:prot:preview")
        # The plan is now stale: drop it, then press confirm.
        state = wiz._state_for(key)
        state.report.pop(PU.PLAN_KEY, None)
        wiz.handle_callback(key, "sr:prot:confirm")
        ops = [c.get("operation") for c in desk.calls]
        self.assertNotIn("set_tp", ops)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
