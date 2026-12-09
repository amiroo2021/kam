"""End-to-end Telegram routing tests for the aggregate TP/SL protection flow.

These tests exercise the REAL incoming-message path: the wizard's
``handle_trade_text`` — the function the Telegram adapter calls from
``_handle_text_message`` before forwarding free text to the conversational
agent.  They deliberately do not call the internal screen renderers, because
those never touch ``state.state`` and therefore cannot reproduce a routing
bug at all.

Regression covered: the aggregate protection flow rendered its "type the
absolute price" prompt but never registered the pending numeric-input state,
so the price the user typed in Telegram was forwarded to the conversational
AI instead of being consumed as the TP/SL price.

No test touches a live venue and no test performs a real write.
"""
from __future__ import annotations

import asyncio
import types
import unittest
from typing import Any, Dict, List, Optional, Tuple

from plugins.trade import wizard as W
from plugins.trade.canonical import (
    CanonicalBalance,
    CanonicalInstrument,
    CanonicalPortfolioSummary,
    CanonicalPosition,
    make_failure,
    make_success,
)
from plugins.trade.summative_protection import DIRECTION_LONG, DIRECTION_SHORT
from plugins.trade.wizard import TradeWizard


CHAT_ID = "64620303"
KEY: Tuple[Any, ...] = (CHAT_ID,)


# ---------------------------------------------------------------------------
# Telegram doubles
# ---------------------------------------------------------------------------


class FakeChat:
    """Minimal python-telegram-bot Chat."""

    def __init__(self, chat_id: int = 64620303) -> None:
        self.id = chat_id
        self.type = "private"


class FakeMessage:
    """Minimal python-telegram-bot Message."""

    def __init__(self, text: str, chat_id: int = 64620303) -> None:
        self.text = text
        self.chat = FakeChat(chat_id)
        self.message_thread_id = None
        self.message_id = 1000


class RecordingAdapter:
    """Captures the screens the wizard sends back to Telegram."""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    async def send_inline_keyboard(
        self,
        chat_id: str,
        text: str,
        buttons: Optional[List[List[Dict[str, str]]]] = None,
        callback_prefix: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Any:
        self.sent.append(
            {
                "chat_id": str(chat_id),
                "text": text,
                "buttons": buttons or [],
                "callback_prefix": callback_prefix,
            }
        )
        return types.SimpleNamespace(message_id=len(self.sent))

    async def send(self, chat_id: str, text: str, **kwargs: Any) -> Any:
        self.sent.append({"chat_id": str(chat_id), "text": text, "buttons": []})
        return types.SimpleNamespace(message_id=len(self.sent))


# ---------------------------------------------------------------------------
# Desk double
# ---------------------------------------------------------------------------


def _zec(side: str) -> CanonicalPosition:
    return CanonicalPosition(
        symbol="ZEC",
        side=side,
        size="1",
        entry_price="700",
        pnl="0",
        exchange_instrument="ZEC",
        mark="700",
        tickets=["1"],
    )


class RoutingDesk:
    """Read-only desk serving one LONG and one SHORT ZEC position."""

    def __init__(self) -> None:
        self.positions: Dict[str, List[CanonicalPosition]] = {
            "bulk/alpha": [_zec("long"), _zec("short")],
        }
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
        op = request.get("operation")
        ex = request.get("exchange") or ""
        ac = request.get("account") or ""
        if op == "balance":
            return make_success(
                op,
                ex,
                ac,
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
            symbol = str(request.get("symbol") or "")
            return make_success(
                op,
                ex,
                ac,
                instrument=CanonicalInstrument(
                    requested_symbol=symbol,
                    symbol=symbol,
                    display_name=symbol,
                    native_symbol=symbol,
                    price_increment="0.01",
                ),
            )
        if op in {"set_tp", "set_sl"}:
            self.writes.append(dict(request))
            return make_success(op, ex, ac)
        raise AssertionError(f"unexpected operation: {op}")


# ---------------------------------------------------------------------------
# The flow under test
# ---------------------------------------------------------------------------


class AggregateTelegramRoutingTest(unittest.TestCase):
    """Drive the aggregate protection flow the way Telegram does."""

    def setUp(self) -> None:
        self.desk = RoutingDesk()
        self.wizard = TradeWizard(tradedesk=self.desk)  # type: ignore[arg-type]
        self.adapter = RecordingAdapter()
        self.clicks: List[Dict[str, Any]] = []
        self._orig_wizard = W._WIZARD
        W._WIZARD = self.wizard
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        W._WIZARD = self._orig_wizard

    # -- helpers ---------------------------------------------------------

    def _click(self, suffix: str) -> str:
        """Simulate a Telegram button press (the callback path).

        The rendered screen is recorded in ``self.clicks`` — separate from
        ``self.adapter.sent``, which records only what the text path sends.
        """
        screen = self.wizard.handle_callback(KEY, suffix)
        self.assertIsNotNone(screen)
        self.clicks.append({"suffix": suffix, "text": screen.text,
                            "buttons": screen.buttons})
        return screen.text

    def _type(self, text: str, adapter: Optional[RecordingAdapter] = None) -> bool:
        """Simulate the user typing free text into Telegram.

        Calls the exact function the Telegram adapter calls in
        ``_handle_text_message`` before forwarding text to the AI.
        Returns True when the wizard consumed the text.
        """
        target = adapter if adapter is not None else self.adapter
        return asyncio.run(W.handle_trade_text(target, FakeMessage(text)))

    def _enter_instrument(self) -> None:
        """Navigate to the ZEC instrument detail screen, as Telegram does."""
        self.wizard.open(KEY)
        self._click("summative_report")
        self._click("sr:n")       # net positions
        self._click("sr:nd:0")   # instrument detail

    def _start(self, operation: str, direction: str) -> str:
        """Open the aggregate flow and pick a direction, as Telegram does."""
        self._enter_instrument()
        self._click(operation)
        return self._click(f"sr:prot:dir:{direction}")

    # -- the regression --------------------------------------------------

    def test_set_tp_short_typing_the_price_is_consumed_not_forwarded_to_the_ai(self) -> None:
        """The core bug: the typed price must not reach the conversational AI."""
        self._start("sr:atp", DIRECTION_SHORT)

        # The price prompt is on screen.
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")

        consumed = self._type("800")

        self.assertTrue(
            consumed,
            "the aggregate TP price was forwarded to the conversational AI "
            "instead of being consumed by the wizard",
        )
        self.assertEqual(len(self.adapter.sent), 1, "no screen was sent back to Telegram")
        self.assertEqual(self.desk.writes, [], "no venue write may happen on price entry")

    def test_set_tp_long_typing_the_price_is_consumed(self) -> None:
        self._start("sr:atp", DIRECTION_LONG)
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        self.assertTrue(self._type("800"))
        self.assertEqual(self.desk.writes, [])

    def test_set_sl_short_typing_the_price_is_consumed(self) -> None:
        self._start("sr:asl", DIRECTION_SHORT)
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        self.assertTrue(self._type("800"))
        self.assertEqual(self.desk.writes, [])

    def test_set_sl_long_typing_the_price_is_consumed(self) -> None:
        self._start("sr:asl", DIRECTION_LONG)
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        self.assertTrue(self._type("800"))
        self.assertEqual(self.desk.writes, [])

    # -- state registration ---------------------------------------------

    def test_the_price_prompt_registers_the_pending_numeric_input_state(self) -> None:
        """The wizard must advertise that it is waiting for free text."""
        self._start("sr:atp", DIRECTION_SHORT)
        self.assertEqual(
            self.wizard._state_for(KEY).state,
            "summative_protection_price",
            "the aggregate flow did not register its pending numeric-input state",
        )

    def test_the_price_continue_route_also_registers_the_pending_state(self) -> None:
        """The wizard exposes a second route into the price prompt."""
        self._enter_instrument()
        self._click("sr:atp")
        self._click("sr:prot:price:continue")
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        self.assertTrue(self._type("600"))
        self.assertEqual(self.desk.writes, [])

    # -- valid input advances -------------------------------------------

    def test_a_valid_price_advances_to_the_accounts_screen(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        self.assertTrue(self._type("600"))
        text = self.adapter.sent[-1]["text"]
        # The account-selection screen is next, not the price prompt.
        self.assertNotIn("Type the absolute price", text)
        self.assertIn("Accounts with matching positions", text)
        # The wizard is no longer waiting for free text.
        self.assertNotEqual(self.wizard._state_for(KEY).state, "summative_protection_price")

    def test_a_valid_price_reaches_the_preview_and_confirmation_screen(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        self._type("600")
        self._click("sr:prot:acct:all")
        self._click("sr:prot:preview")
        preview = self.clicks[-1]["text"]
        self.assertIn("600", preview)
        self.assertIn("Confirm to apply to", preview)
        callbacks = [b.get("callback_data", "") for row in self.clicks[-1]["buttons"]
                     for b in row]
        self.assertTrue(any(c.startswith("sr:prot:confirm:") and len(c)>len("sr:prot:confirm:") for c in callbacks))
        # Reaching the preview must not write to any venue.
        self.assertEqual(self.desk.writes, [])

    # -- invalid input ---------------------------------------------------

    def test_invalid_input_shows_an_explicit_error_and_allows_re_entry(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        self.assertTrue(self._type("not-a-number"))
        text = self.adapter.sent[-1]["text"]
        self.assertIn("not a valid price", text.lower())
        # The prompt stays on screen and the state stays registered.
        self.assertIn("Type the absolute price", text)
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        # Re-entry works.
        self.assertTrue(self._type("600"))
        self.assertNotIn("not a valid price", self.adapter.sent[-1]["text"].lower())

    def test_a_non_positive_price_is_rejected(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        self.assertTrue(self._type("0"))
        self.assertIn("not a valid price", self.adapter.sent[-1]["text"].lower())
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")

    # -- leaving the flow clears the pending state -----------------------

    def test_back_from_the_price_prompt_returns_to_the_direction_screen(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        self._click("sr:prot:back:dir")
        self.assertNotEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        # Free text must fall through to the AI again.
        self.assertFalse(self._type("800"))

    def test_home_clears_the_pending_price_input_state(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        self._click("sr:h")
        self.assertNotEqual(
            self.wizard._state_for(KEY).state,
            "summative_protection_price",
            "Home left the wizard waiting for a price",
        )
        self.assertFalse(self._type("800"))

    def test_reset_clears_the_pending_price_input_state(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        self.wizard.reset(KEY)
        self.assertFalse(self._type("800"))

    # -- removals never wait for a price ---------------------------------

    def test_remove_tp_does_not_wait_for_a_price(self) -> None:
        self._start("sr:rtp", DIRECTION_SHORT)
        self.assertNotEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        self.assertFalse(self._type("800"))

    def test_remove_sl_does_not_wait_for_a_price(self) -> None:
        self._start("sr:rsl", DIRECTION_SHORT)
        self.assertNotEqual(self.wizard._state_for(KEY).state, "summative_protection_price")
        self.assertFalse(self._type("800"))

    # -- chat binding ----------------------------------------------------

    def test_the_price_is_consumed_only_in_the_owning_chat(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        other = RecordingAdapter()
        consumed = asyncio.run(
            W.handle_trade_text(other, FakeMessage("800", chat_id=999))
        )
        self.assertFalse(consumed, "another chat must not consume the price")
        self.assertEqual(other.sent, [])


# ---------------------------------------------------------------------------
# Adapter-level routing
# ---------------------------------------------------------------------------


class _AdapterHarness:
    """Drives the Telegram adapter's real ``_handle_text_message`` entry point.

    Only the transport seams the adapter touches for a plain DM text message
    are stubbed.  ``enqueued`` records anything that would be handed to the
    conversational agent — it must stay empty for a wizard-handled message.
    """

    def __init__(self, wizard: TradeWizard) -> None:
        from plugins.platforms.telegram.adapter import TelegramAdapter

        self._adapter = TelegramAdapter.__new__(TelegramAdapter)
        self.wizard = wizard
        self.enqueued: List[Any] = []
        self.sent: List[Dict[str, Any]] = []

        # transport seams
        self._adapter._effective_update_message = lambda update: update.message
        self._adapter._is_user_authorized_from_message = lambda msg: True
        self._adapter._gate_or_observe = lambda msg, update, kind: True
        self._adapter._ensure_forum_commands = _async_none
        self._adapter._build_triggered_event = _build_event
        self._adapter._enqueue_text_event = self._enqueue
        self._adapter.send_inline_keyboard = self._send_inline_keyboard
        self._adapter.send = self._send

    def _enqueue(self, event: Any) -> None:
        # The real adapter's _enqueue_text_event is synchronous.
        self.enqueued.append(event)

    async def _send_inline_keyboard(
        self,
        chat_id: str,
        text: str,
        buttons: Optional[List[List[Dict[str, str]]]] = None,
        callback_prefix: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Any:
        self.sent.append({"chat_id": str(chat_id), "text": text,
                          "buttons": buttons or []})
        return types.SimpleNamespace(message_id=len(self.sent))

    async def _send(self, chat_id: str, text: str, **kwargs: Any) -> Any:
        self.sent.append({"chat_id": str(chat_id), "text": text, "buttons": []})
        return types.SimpleNamespace(message_id=len(self.sent))

    async def handle_text_message(self, text: str, chat_id: int = 64620303) -> None:
        await self._adapter._handle_text_message(
            types.SimpleNamespace(message=FakeMessage(text, chat_id)),
            None,
        )


async def _async_none(*args: Any, **kwargs: Any) -> None:
    return None


async def _build_event(msg: Any, *args: Any, **kwargs: Any) -> Any:
    """The adapter awaits this with the effective message, not the update."""
    return types.SimpleNamespace(text=getattr(msg, "text", ""))


class AdapterRoutingTest(unittest.TestCase):
    """The adapter must not forward a wizard-handled price to the agent."""

    def setUp(self) -> None:
        self.desk = RoutingDesk()
        self.wizard = TradeWizard(tradedesk=self.desk)  # type: ignore[arg-type]
        self._orig_wizard = W._WIZARD
        W._WIZARD = self.wizard
        self.addCleanup(self._restore)
        self.harness = _AdapterHarness(self.wizard)

    def _restore(self) -> None:
        W._WIZARD = self._orig_wizard

    def _start(self, operation: str, direction: str) -> None:
        self.wizard.open(KEY)
        self.wizard.handle_callback(KEY, "summative_report")
        self.wizard.handle_callback(KEY, "sr:n")
        self.wizard.handle_callback(KEY, "sr:nd:0")
        self.wizard.handle_callback(KEY, operation)
        self.wizard.handle_callback(KEY, f"sr:prot:dir:{direction}")

    def test_the_adapter_does_not_forward_the_price_to_the_agent(self) -> None:
        self._start("sr:atp", DIRECTION_SHORT)
        self.assertEqual(self.wizard._state_for(KEY).state, "summative_protection_price")

        asyncio.run(self.harness.handle_text_message("800"))

        self.assertEqual(
            self.harness.enqueued,
            [],
            "the typed price was handed to the conversational agent",
        )
        self.assertTrue(self.harness.sent, "no screen was sent back to Telegram")
        self.assertEqual(self.desk.writes, [])

    def test_the_adapter_still_forwards_ordinary_chat_to_the_agent(self) -> None:
        """With no pending wizard input, free text still reaches the agent."""
        self.wizard.open(KEY)
        self.wizard.handle_callback(KEY, "summative_report")
        asyncio.run(self.harness.handle_text_message("hello there"))
        self.assertEqual(len(self.harness.enqueued), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
