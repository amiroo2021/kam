"""Deterministic Telegram wizard state machine.

This module is exchange-agnostic. It knows generic concepts (``exchange``,
``account``, ``balance``, ``orders``, etc.) and exchanges Telegram user
navigation into canonical TradeDesk requests. It NEVER inspects
environment variables, credential names, or exchange-specific response
shapes.

States (encoded as strings, stored per chat_id):

- ``"select_exchange"`` — first screen; user picks an exchange.
- ``"select_account"``  — user has picked an exchange; picks an account.
- ``"action"``          — user has picked an account; picks an action.
- ``"balance"``         — balance view; refresh returns to itself.
- ``"summative_report"`` — multi-exchange open-position portfolio reports.
- ``"positions_orders"`` — read-only positions & orders view.
- ``"new_order"``        — new-order symbol chooser.
- ``"ladder"``          — ladder flow root.
- ``"awaiting_symbol"``  — the wizard is waiting for free text.

Navigation is keyed by the chat_id (or a tuple of chat_id+thread_id)
passed in by the caller. The wizard keeps state in a small in-memory
dict — sufficient for the current trade flow.

The module exposes two top-level functions for direct dispatch from
the Telegram adapter:

    handle_trade_command(adapter, msg)
    handle_trade_callback(adapter, query, data)

These wrap the TradeWizard class. The adapter calls them directly from
its own _handle_command and _handle_callback_query paths; the adapter
does not use a plugin-handler registry for /trade.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from difflib import SequenceMatcher
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote, unquote

from .canonical import (
    GENERIC_ACTIONS,
    GENERIC_ACTION_LABELS,
    PHASE1_IMPLEMENTED_ACTIONS,
    CanonicalResponse,
)
from . import portfolio_report as portfolio
from . import summative_protection as protection
from . import summative_protection_exec as protection_exec
from . import summative_protection_ui as summative_protection_ui
from . import summative_report_ui
from .tradedesk import TradeDesk, get_tradedesk
from .trade_client import frontend_client

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Button layout
# ---------------------------------------------------------------------------

# Tuple list: (label, callback_data suffix). The wizard emits
# callback_data suffixes; the adapter's send_inline_keyboard helper
# prefixes them with the namespace token (``trade:``) on the wire.
BUTTON_EXIT = ("\u2715 Exit", "exit")
BUTTON_BACK = ("\u25c0\ufe0f Back", "back")
BUTTON_REFRESH = ("\u21bb Refresh", "refresh")
BUTTON_SUMMATIVE_REPORT = ("\U0001f4ca Summative Report", "summative_report")
BUTTON_SR_POSITIONS = ("\U0001f4ca Positions by Symbol", "sr:p")
BUTTON_SR_PNL_EX = ("\U0001f3e6 PnL by Exchange", "sr:e")
BUTTON_SR_TOTAL_PNL = ("\U0001f4b0 Total Floating PnL", "sr:t")
BUTTON_SR_EQUITY = ("\U0001f4bc Total Equity", "sr:q")
BUTTON_SR_RISK = ("\u26a0\ufe0f Risk & Exposure", "sr:r")
BUTTON_SR_FILTER = ("\U0001f50e Filter Exchange / Account", "sr:f")
BUTTON_CONTINUE = ("Continue", "continue")
BUTTON_SYMBOL_BTC = ("BTC", "symbol:BTC")
BUTTON_SYMBOL_ETH = ("ETH", "symbol:ETH")
BUTTON_SYMBOL_HYPE = ("HYPE", "symbol:HYPE")
BUTTON_SYMBOL_SOL = ("SOL", "symbol:SOL")
BUTTON_OTHER_SYMBOL = ("Other...", "symbol:other")
BUTTON_NEW_ORDER_BUY = ("🔵 Buy", "side:buy")
BUTTON_NEW_ORDER_SELL = ("🔴 Sell", "side:sell")
BUTTON_ORDER_LIMIT = ("Limit", "otype:limit")
BUTTON_ORDER_MARKET = ("Market", "otype:market")
BUTTON_CONFIRM_ORDER = ("✅ Confirm Order", "confirm")
BUTTON_LADDER_HALF_GAUSSIAN = ("Half Gaussian", "distribution:half_gaussian")
BUTTON_LADDER_UNIFORM = ("Uniform", "distribution:uniform")
BUTTON_LADDER_BUY = ("Buy", "side:buy")
BUTTON_LADDER_SELL = ("Sell", "side:sell")
BUTTON_LADDER_CONFIRM = ("✅ Confirm", "confirm")
BUTTON_LADDER_INSPECT = ("Inspect incomplete ladder", "inspect")
BUTTON_LADDER_RESUME = ("Resume unsubmitted", "resume")
BUTTON_LADDER_RESUME_CONFIRM = ("✅ Confirm resume", "resume_confirm")


def _int_count(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _decimal_or_zero(value: Any) -> Decimal:
    try:
        return Decimal(str(value if value not in (None, "") else "0"))
    except Exception:  # noqa: BLE001
        return Decimal("0")


def _aftermath_volume_breakdown_lines(data: Optional[Mapping[str, Any]] = None) -> List[str]:
    """Phase 2 display: every volume category shown separately.

    Remaining eligible volume = definitively failed (pre-submission build/gas
    rejections) + unsubmitted. Lot-size flooring is reported as the gap between
    requested volume and the quantized executable target, not as missing orders.
    """
    payload = dict(data or {})
    failed = _decimal_or_zero(payload.get("failed_volume"))
    unsubmitted = _decimal_or_zero(payload.get("unsubmitted_volume"))
    remaining_eligible = failed + unsubmitted
    requested_n = payload.get("requested_order_count") or payload.get("order_count") or "—"
    requested_v = payload.get("requested_volume") or payload.get("total_volume") or "—"
    target = payload.get("executable_target_volume") or payload.get("quantized_total_volume") or "—"
    return [
        f"Requested: {requested_n} orders / {requested_v}",
        f"Executable target (lot-rounded): {target}",
        f"Confirmed: {payload.get('confirmed_order_count') or 0} orders / {payload.get('confirmed_volume') or '0'}",
        f"Definitively failed (not submitted): {payload.get('failed_order_count') or 0} orders / {payload.get('failed_volume') or '0'}",
        f"Unsubmitted: {payload.get('unsubmitted_order_count') or 0} orders / {payload.get('unsubmitted_volume') or '0'}",
        f"Unknown: {payload.get('unknown_order_count') or 0} orders / {payload.get('unknown_volume') or '0'}",
        f"Remaining eligible volume: {remaining_eligible if (failed or unsubmitted) else '0'}",
    ]


def _aftermath_ladder_fully_complete(data: Optional[Mapping[str, Any]] = None, ladder_obj: Any = None) -> bool:
    """True when every intended child is confirmed.

    Completion is by child counts, not by comparing requested volume to the
    venue-rounded executable total (lot-size flooring can drop dust).
    """
    payload = dict(data or {})
    requested = payload.get("requested_order_count")
    confirmed = payload.get("confirmed_order_count")
    if requested is None and ladder_obj is not None:
        requested = getattr(ladder_obj, "requested_order_count", None)
    if confirmed is None and ladder_obj is not None:
        confirmed = getattr(ladder_obj, "accepted_child_count", None) or getattr(ladder_obj, "submitted_order_count", None)
    unknown = _int_count(payload.get("unknown_order_count"), _int_count(getattr(ladder_obj, "uncertain_child_count", 0)))
    failed = _int_count(payload.get("failed_order_count"), _int_count(getattr(ladder_obj, "rejected_child_count", 0)))
    unsubmitted = _int_count(payload.get("unsubmitted_order_count"), _int_count(getattr(ladder_obj, "not_attempted_child_count", 0)))
    requested_n = _int_count(requested)
    confirmed_n = _int_count(confirmed)
    if requested_n > 0 and confirmed_n == requested_n and unknown == 0 and failed == 0 and unsubmitted == 0:
        return True
    if ladder_obj is not None and bool(getattr(ladder_obj, "verified", False)) and not bool(getattr(ladder_obj, "partial", False)):
        return True
    return False
# Trade 2.0 — instrument resolution confirm / failure actions.
BUTTON_RESOLVE_AGREE = ("Agree", "resolve:agree")
BUTTON_RESOLVE_OTHER = ("Other...", "resolve:other")
BUTTON_RESOLVE_RETRY = ("Retry", "resolve:retry")
# Max priced instrument buttons on the picker (plus Other...).
_INSTRUMENT_PICK_MAX = 5


def _button_row(label: str, callback_suffix: str) -> Dict[str, str]:
    """Build a single button dict in the canonical button shape."""
    return {"text": label, "callback_data": callback_suffix}


def _render_error_lines(error: Any, fallback_message: str) -> List[str]:
    if error is None:
        return ["", fallback_message]
    lines = ["", f"Error: {error.message}"]
    exchange_reason = getattr(error, "exchange_reason", None)
    if isinstance(exchange_reason, str) and exchange_reason.strip():
        lines.append(f"Reason: {exchange_reason}")
    lines.append(f"({error.code})")
    return lines


def _comma_format(value: Any) -> str:
    """Format a numeric string with thousands separators without rounding."""
    if value is None:
        return "—"
    text = str(value).strip()
    if not text:
        return "—"
    try:
        decimal_value = Decimal(text)
    except Exception:  # noqa: BLE001
        return text
    rendered = format(decimal_value, "f")
    sign = ""
    if rendered.startswith(("+", "-")):
        sign, rendered = rendered[0], rendered[1:]
    integer, dot, fraction = rendered.partition(".")
    try:
        integer = f"{int(integer):,}"
    except Exception:  # noqa: BLE001
        pass
    return f"{sign}{integer}{dot}{fraction}"


def _pnl_format(value: Any) -> str:
    """Format PnL with an explicit sign and two decimals."""
    if value is None:
        return "—"
    try:
        decimal_value = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return "—"
    quantized = decimal_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "+" if quantized >= 0 else "-"
    magnitude = abs(quantized)
    return f"{sign}{format(magnitude, 'f')}"


def _direction_emoji(side: Any) -> str:
    text = str(side or "").strip().lower()
    if text in {"long", "buy", "b"}:
        return "🔵"
    if text in {"short", "sell", "s"}:
        return "🔴"
    return "⚪"


def _display_or_dash(value: Any) -> str:
    return _comma_format(value)


def _wizard_decimal(value: Any) -> Optional[Decimal]:
    """Parse a numeric display value; return None if missing/invalid."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if not text or text in {"—", "-", "None", "null"}:
        return None
    try:
        return Decimal(text)
    except Exception:  # noqa: BLE001
        return None


def _format_money(value: Decimal, places: str = "0.01") -> str:
    try:
        quantized = value.quantize(Decimal(places), rounding=ROUND_HALF_UP)
    except Exception:  # noqa: BLE001
        quantized = value
    return _comma_format(format(quantized, "f"))


def _display_protection(value: Any, count: Any = None) -> str:
    text = _display_or_dash(value)
    try:
        count_value = int(count) if count is not None else None
    except Exception:
        count_value = None
    if text == "—":
        return text
    if count_value is not None and count_value > 1:
        return f"{text} (multiple)"
    return text


def _request_side(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"buy", "long", "b"}:
        return "buy"
    if text in {"sell", "short", "s"}:
        return "sell"
    return text


def _account_option_parts(entry: Any) -> Tuple[Optional[str], Optional[str]]:
    if isinstance(entry, str):
        alias = entry.strip()
        return (alias or None, alias or None)
    if isinstance(entry, dict):
        alias = str(entry.get("account", "")).strip()
        if not alias:
            return (None, None)
        label = str(entry.get("label", alias)).strip() or alias
        return (alias, label)
    return (None, None)


def _rounded_money_display(value: Any) -> str:
    """Render price-like values to at most two decimals for compact menus.

    Sub-cent values keep up to 8 decimals so cheap assets never collapse to
    ``0.00``; everything at or above 0.01 is capped at two decimals.
    """
    try:
        number = Decimal(str(value))
    except Exception:
        return _display_or_dash(value)
    if not number.is_finite():
        return _display_or_dash(value)
    if abs(number) < Decimal("0.01"):
        quantum = Decimal("0.00000001")
    else:
        quantum = Decimal("0.01")
    rounded = number.quantize(quantum, rounding=ROUND_HALF_UP)
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".") or "0"
    integer, dot, fraction = text.partition(".")
    try:
        integer = f"{int(integer):,}"
    except Exception:  # noqa: BLE001
        pass
    return f"{integer}{dot}{fraction}"


def _order_group_summary_line(group: Any) -> str:
    symbol = str(getattr(group, "symbol", "")).strip() or "Symbol"
    side = str(getattr(group, "side", "")).strip().lower() or "side"
    count = int(getattr(group, "order_count", 0) or 0)
    total_size = _display_or_dash(getattr(group, "total_size", ""))
    vwap = _rounded_money_display(getattr(group, "vwap", ""))
    min_price = _rounded_money_display(getattr(group, "min_price", ""))
    max_price = _rounded_money_display(getattr(group, "max_price", ""))
    display_type = str(getattr(group, "display_type", "") or "").strip()
    classification = str(getattr(group, "classification", "") or "").strip()
    kind_label = display_type or (
        "TAKE PROFIT"
        if classification == "take_profit"
        else "STOP LOSS"
        if classification == "stop_loss"
        else "TRIGGER"
        if classification == "trigger"
        else f"{side}"
    )
    count_label = "order" if count == 1 else "orders"
    if min_price == max_price:
        price_fragment = f"VWAP {vwap} · @ {min_price}"
    else:
        price_fragment = f"VWAP {vwap} · range {min_price}-{max_price}"
    trigger = getattr(group, "trigger_price", None)
    if trigger:
        price_fragment = f"trigger {trigger} · {price_fragment}"
    return "\n".join(
        [
            f"{_direction_emoji(side)} {symbol} {kind_label}",
            f"{count} {count_label} · total size {total_size}",
            price_fragment,
        ]
    )


def _order_group_button_text(group: Any) -> str:
    side = str(getattr(group, "side", "")).strip().title() or "Side"
    symbol = str(getattr(group, "symbol", "")).strip() or "Symbol"
    count = getattr(group, "order_count", 0)
    display_type = str(getattr(group, "display_type", "") or "").strip()
    classification = str(getattr(group, "classification", "") or "").strip()
    kind = display_type or (
        "TP"
        if classification == "take_profit"
        else "SL"
        if classification == "stop_loss"
        else side
    )
    return f"{_direction_emoji(getattr(group, 'side', ''))} {symbol} {kind} -- {count} orders"


def _position_field(position: Any, key: str, default: Any = None) -> Any:
    if isinstance(position, dict):
        return position.get(key, default)
    return getattr(position, key, default)


def _position_group_summary_line(position: Any) -> str:
    symbol = str(_position_field(position, "symbol") or "").strip() or "Symbol"
    side = str(_position_field(position, "side") or "").strip()
    count = int(_position_field(position, "count") or 0)
    size = str(_position_field(position, "size") or "").strip() or "—"
    min_price = str(_position_field(position, "min_price") or "").strip()
    max_price = str(_position_field(position, "max_price") or "").strip()
    vwap = str(_position_field(position, "entry_price") or _position_field(position, "vwap") or "").strip() or "—"
    if not min_price:
        min_price = vwap
    if not max_price:
        max_price = min_price
    # Prices/VWAP are broker values: cap at two decimals so long Decimal
    # divisions (VWAP) never leak 28 significant digits into the menu.
    min_price = _rounded_money_display(min_price)
    max_price = _rounded_money_display(max_price)
    vwap = _rounded_money_display(vwap)
    # Group PnL is the sum of every position on this symbol+side.
    pnl = _pnl_format(_position_field(position, "pnl"))
    return (
        f"{_direction_emoji(side)} {symbol} ({count}) vol:{size} "
        f"range:{min_price}–{max_price} vwap:{vwap} pnl:{pnl}"
    )


def _position_group_button_text(position: Any) -> str:
    symbol = str(_position_field(position, "symbol") or "").strip() or "Symbol"
    side = str(_position_field(position, "side") or "").strip()
    count = int(_position_field(position, "count") or 0)
    return f"{_direction_emoji(side)} {symbol} ({count})"


# ---------------------------------------------------------------------------
# Screen rendering
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Screen:
    """A single rendered wizard screen.

    Attributes:
        text: Human-readable text body (Markdown-safe; the Telegram
            adapter is responsible for any final Markdown escaping).
        buttons: List of button rows. Each row is a list of button
            dicts with ``text`` and ``callback_data``. The wizard
            emits callback suffixes only; the caller assembles the
            transport-specific prefix.
        state: Next wizard state to persist for this chat.
    """

    text: str
    buttons: List[List[Dict[str, str]]]
    state: str


@dataclass
class WizardState:
    """Per-chat wizard state.

    Holds the selected exchange and account (when applicable), and the
    current screen position. The telegram adapter is responsible for
    passing in a stable chat key (e.g. ``(chat_id, thread_id)``).
    """

    state: str = "select_exchange"
    exchange: Optional[str] = None
    account: Optional[str] = None
    symbol: Optional[str] = None
    requested_symbol: Optional[str] = None
    resolved_instrument: Optional[Dict[str, Any]] = None
    # Ranked venue instruments for the picker (symbol + optional price).
    instrument_candidates: List[Dict[str, Any]] = field(default_factory=list)
    order: Dict[str, Any] = field(default_factory=dict)
    last_pending_id: Optional[str] = None
    flow: Optional[str] = None
    ladder: Dict[str, Any] = field(default_factory=dict)
    cancel: Dict[str, Any] = field(default_factory=dict)
    positions: List[Dict[str, Any]] = field(default_factory=list)
    position: Dict[str, Any] = field(default_factory=dict)
    position_action: Dict[str, Any] = field(default_factory=dict)
    position_legs: List[Dict[str, Any]] = field(default_factory=list)
    position_group: Dict[str, Any] = field(default_factory=dict)
    # Summative Report navigation context (indices into the cached snapshot).
    report: Dict[str, Any] = field(default_factory=dict)
    # Cached list screens so Back/Exit never re-hit the exchange.
    menu_cache: Dict[str, Any] = field(default_factory=dict)


def _new_order_fields(state) -> dict:
    otype = str(state.order.get("order_type") or "limit").strip().lower() or "limit"
    fields = {
        "operation": "new_order",
        "exchange": state.exchange or "",
        "account": state.account or "",
        "symbol": state.order.get("symbol") or state.symbol or "",
        "side": state.order.get("side") or "",
        "order_type": otype,
        "volume": state.order.get("volume") or "",
    }
    if otype != "market":
        fields["price"] = state.order.get("price") or ""
    return fields


def _ladder_fields(state) -> dict:
    ladder = state.ladder
    return {
        "operation": "ladder",
        "exchange": state.exchange or "",
        "account": state.account or "",
        "symbol": ladder.get("symbol") or state.symbol or "",
        "side": ladder.get("side") or "",
        "distribution": ladder.get("distribution") or "",
        "order_count": ladder.get("order_count") or "",
        "total_volume": ladder.get("total_volume") or "",
        "start_price": ladder.get("start_price") or "",
        "end_price": ladder.get("end_price") or "",
    }


class TradeWizard:
    """Telegram wizard state machine.

    Stateless except for an in-memory ``_states`` dict keyed by chat
    key. The trade plugin owns the instance; no global state.
    """

    # Callback suffix -> wizard action. The wizard never inspects
    # exchange names; only generic actions like "select_exchange" or
    # "pick_account_<alias>".
    CALLBACK_SEP = ":"

    def __init__(self, tradedesk: Optional[TradeDesk] = None) -> None:
        self._desk = tradedesk or frontend_client("telegram", get_tradedesk())
        self._states: Dict[Tuple[Any, ...], WizardState] = {}

    # -- state helpers ---------------------------------------------------

    def _state_for(self, chat_key: Tuple[Any, ...]) -> WizardState:
        state = self._states.get(chat_key)
        if state is None:
            state = WizardState()
            self._states[chat_key] = state
        return state

    def reset(self, chat_key: Tuple[Any, ...]) -> None:
        self._states.pop(chat_key, None)

    def _cached_list_screen(self, chat_key: Tuple[Any, ...], name: str) -> Optional[Screen]:
        state = self._state_for(chat_key)
        entry = state.menu_cache.get(name)
        if not isinstance(entry, dict):
            return None
        if entry.get("exchange") != state.exchange or entry.get("account") != state.account:
            return None
        screen = entry.get("screen")
        if not isinstance(screen, Screen):
            return None
        state.state = screen.state
        if name == "cancel_orders" and entry.get("pending") is not None:
            state.cancel["_pending"] = list(entry.get("pending") or [])
        if name in {"positions_orders", "positions_management"}:
            if entry.get("positions") is not None:
                state.positions = list(entry.get("positions") or [])
            if entry.get("position_legs") is not None:
                state.position_legs = list(entry.get("position_legs") or [])
        return screen

    def _store_list_screen(self, chat_key: Tuple[Any, ...], name: str, screen: Screen, **extra: Any) -> Screen:
        state = self._state_for(chat_key)
        payload = {"exchange": state.exchange, "account": state.account, "screen": screen}
        payload.update(extra)
        state.menu_cache[name] = payload
        return screen

    def _invalidate_list_screens(self, chat_key: Tuple[Any, ...]) -> None:
        state = self._state_for(chat_key)
        for name in ("cancel_orders", "positions_orders", "positions_management"):
            state.menu_cache.pop(name, None)

    # -- public entry points --------------------------------------------

    def open(self, chat_key: Tuple[Any, ...]) -> Screen:
        """Open the wizard at the first screen."""
        self._states.pop(chat_key, None)
        return self._render_select_exchange(chat_key)

    def handle_text(self, chat_key: Tuple[Any, ...], text: str) -> Optional[Screen]:
        """Consume free-text input only when the wizard is explicitly waiting.

        Returns a Screen when the text was consumed, or None when the
        wizard is not in a free-text state and the caller should continue
        normal Hermes dispatch.
        """
        state = self._state_for(chat_key)
        if state.state == "awaiting_symbol":
            return self._handle_awaiting_symbol(chat_key, text)
        if state.state == "awaiting_native_symbol":
            return self._handle_awaiting_native_symbol(chat_key, text)
        if state.state in {
            "awaiting_volume",
            "awaiting_price",
            "awaiting_tp_price",
            "awaiting_sl_price",
            "awaiting_ladder_order_count",
            "awaiting_ladder_total_volume",
            "awaiting_ladder_start_price",
            "awaiting_ladder_end_price",
        }:
            return self._handle_awaiting_text(chat_key, text)
        if state.state == "summative_protection_price":
            # An explicit command is NEVER a price.  "/start", "/trade" and
            # friends must fall through to normal command dispatch instead
            # of being swallowed as a protection price.
            stripped = str(text or "").strip()
            if stripped.startswith("/"):
                return None
            return self._handle_summative_protection_price(chat_key, text)
        return None

    def handle_callback(
        self,
        chat_key: Tuple[Any, ...],
        callback_suffix: str,
    ) -> Screen:
        t0 = time.perf_counter()
        suffix = (callback_suffix or "").strip()
        try:
            return self._dispatch_callback(chat_key, suffix)
        finally:
            logger.info(
                "trade wizard callback suffix=%s elapsed_ms=%.0f",
                suffix[:48],
                (time.perf_counter() - t0) * 1000,
            )

    def _dispatch_callback(
        self,
        chat_key: Tuple[Any, ...],
        suffix: str,
    ) -> Screen:
        """Advance the wizard based on a callback suffix from a button.

        The direct-dispatch helper passes the already-stripped
        suffix (everything after ``trade:``). The wizard never
        inspects exchange names.
        """
        state = self._state_for(chat_key)
        if suffix.startswith("receipt:"):
            from .confirmation import read_receipt
            ident = suffix.removeprefix("receipt:")
            if not ident or state.last_pending_id != ident:
                return self._stale_preview(state)
            row = read_receipt(self._desk, ident) or {"message": "Status unavailable. Do not resubmit."}
            return self._receipt_screen(state, ident, row["message"])
        if state.state == "ladder_resume_confirm" and suffix.startswith("resume_confirm:"):
            return self._handle_ladder_confirm(chat_key, suffix)
        if suffix.startswith("resume_confirm:"):
            return self._stale_preview(state)
        if state.state == "ladder_resume_confirm":
            state.state = "ladder_inspect"
        # Leaving the aggregate preview invalidates its old keyboard.
        state.report.pop(summative_protection_ui.JOB_KEY, None)

        if suffix == "exit":
            self.reset(chat_key)
            return Screen(
                text="Trade closed.",
                buttons=[],
                state="closed",
            )

        if state.state == "select_exchange":
            return self._handle_select_exchange(chat_key, suffix)
        if state.state == "select_account":
            return self._handle_select_account(chat_key, suffix)
        if state.state == "action":
            return self._handle_action(chat_key, suffix)
        if state.state == "balance":
            return self._handle_balance(chat_key, suffix)
        if state.state == "summative_report":
            if suffix.startswith(summative_protection_ui.PROT_PREFIX + ":"):
                return self._handle_summative_protection(chat_key, suffix)
            return self._handle_summative_report(chat_key, suffix)
        if state.state == "summative_protection_price":
            # The wizard is waiting for the typed price.  A button press here
            # (Back, Home, or a report navigation) must leave the pending
            # input state instead of falling through to "unknown state",
            # which would restart the wizard and lose the flow.
            return self._handle_summative_protection_price_callback(
                chat_key, suffix
            )
        if state.state == "positions_orders":
            return self._handle_positions_orders(chat_key, suffix)
        if state.state == "positions_management":
            return self._handle_positions_management(chat_key, suffix)
        if state.state == "position_group":
            return self._handle_position_group(chat_key, suffix)
        if state.state == "position_detail":
            return self._handle_position_detail(chat_key, suffix)
        if state.state == "awaiting_tp_price":
            return self._handle_position_tp_input(chat_key, suffix)
        if state.state == "position_tp_confirm":
            return self._handle_position_tp_confirm(chat_key, suffix)
        if state.state == "awaiting_sl_price":
            return self._handle_position_sl_input(chat_key, suffix)
        if state.state == "position_sl_confirm":
            return self._handle_position_sl_confirm(chat_key, suffix)
        if state.state == "position_close_confirm":
            return self._handle_position_close_confirm(chat_key, suffix)
        if state.state == "position_action_result":
            return self._handle_position_action_result(chat_key, suffix)
        if state.state == "new_order":
            return self._handle_new_order(chat_key, suffix)
        if state.state == "new_order_side":
            return self._handle_new_order_side(chat_key, suffix)
        if state.state == "new_order_type":
            return self._handle_new_order_type(chat_key, suffix)
        if state.state == "new_order_confirm":
            return self._handle_new_order_confirm(chat_key, suffix)
        if state.state == "new_order_result":
            return self._handle_new_order_result(chat_key, suffix)
        if state.state == "awaiting_volume":
            return self._handle_new_order_text_callback(chat_key, suffix, "volume")
        if state.state == "awaiting_price":
            return self._handle_new_order_text_callback(chat_key, suffix, "price")
        if state.state == "ladder":
            return self._handle_ladder(chat_key, suffix)
        if state.state == "ladder_symbol":
            return self._handle_ladder_symbol(chat_key, suffix)
        if state.state == "ladder_side":
            return self._handle_ladder_side(chat_key, suffix)
        if state.state == "ladder_confirm":
            return self._handle_ladder_confirm(chat_key, suffix)
        if state.state == "ladder_submitting" and state.exchange in {"pacifica", "lighter", "aftermath"}:
            # A duplicate Telegram Confirm must not create a second ladder.
            venue = {"pacifica": "Pacifica", "lighter": "Lighter"}.get(state.exchange or "", "Aftermath")
            return Screen(text=f"{venue} ladder already submitting; wait for its result.",
                          buttons=[], state="ladder_submitting")
        if state.state == "ladder_result":
            return self._handle_ladder_result(chat_key, suffix)
        if state.state == "ladder_inspect":
            return self._handle_aftermath_incomplete_ladder(chat_key, suffix)
        if state.state == "cancel_orders":
            return self._handle_cancel_orders(chat_key, suffix)
        if state.state == "cancel_group":
            return self._handle_mt5_cancel_group(chat_key, suffix)
        if state.state == "cancel_ticket_confirm":
            return self._handle_mt5_cancel_ticket_confirm(chat_key, suffix)
        if state.state == "cancel_group_confirm":
            return self._handle_cancel_group_confirm(chat_key, suffix)
        if state.state == "cancel_result":
            return self._handle_cancel_result(chat_key, suffix)
        if state.state == "awaiting_symbol":
            return self._handle_awaiting_symbol_callback(chat_key, suffix)
        if state.state == "instrument_confirm":
            return self._handle_instrument_confirm(chat_key, suffix)
        if state.state == "instrument_unresolved":
            return self._handle_instrument_unresolved(chat_key, suffix)
        if state.state == "awaiting_native_symbol":
            return self._handle_awaiting_native_symbol_callback(chat_key, suffix)
        if state.state == "awaiting_ladder_order_count":
            return self._handle_ladder_text_callback(chat_key, suffix, "order_count")
        if state.state == "awaiting_ladder_total_volume":
            return self._handle_ladder_text_callback(chat_key, suffix, "total_volume")
        if state.state == "awaiting_ladder_start_price":
            return self._handle_ladder_text_callback(chat_key, suffix, "start_price")
        if state.state == "awaiting_ladder_end_price":
            return self._handle_ladder_text_callback(chat_key, suffix, "end_price")

        # Unknown state — restart.
        return self.open(chat_key)

    # -- first screen ----------------------------------------------------

    def _render_select_exchange(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "select_exchange"
        exchanges = self._desk.list_exchanges()
        if not exchanges:
            return Screen(
                text=(
                    "Trade\n\n"
                    "No exchanges are currently available.\n"
                    "Add an ``x_<exchange>_agent.py`` module to the trade "
                    "plugin's agents directory and try again."
                ),
                buttons=[[_button_row(*BUTTON_EXIT)]],
                state="select_exchange",
            )

        rows: List[List[Dict[str, str]]] = []
        for ex in exchanges:
            rows.append([_button_row(ex, f"exchange:{ex}")])
        rows.append([_button_row(*BUTTON_SUMMATIVE_REPORT)])
        rows.append([_button_row(*BUTTON_EXIT)])
        return Screen(
            text=(
                "Trade\n\n"
                "Select Exchange:"
            ),
            buttons=rows,
            state="select_exchange",
        )

    def _handle_select_exchange(
        self,
        chat_key: Tuple[Any, ...],
        suffix: str,
    ) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            return self.open(chat_key)
        if suffix == "summative_report":
            return self._render_summative_report(chat_key, refresh=False)
        if not suffix.startswith("exchange:"):
            return self._render_select_exchange(chat_key)
        exchange = suffix[len("exchange:"):].strip()
        if not exchange or exchange not in self._desk.list_exchanges():
            return self._render_select_exchange(chat_key)
        state.exchange = exchange
        return self._render_select_account(chat_key)

    # -- account screen --------------------------------------------------

    def _render_select_account(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "select_account"
        exchange = state.exchange or ""
        accounts = self._desk.list_accounts(exchange) if exchange else []
        if not accounts:
            state.exchange = None
            return Screen(
                text=(
                    f"Trade\n\n"
                    f"Exchange: {exchange}\n\n"
                    "No accounts are configured for this exchange."
                ),
                buttons=[
                    [
                        _button_row(*BUTTON_BACK),
                        _button_row(*BUTTON_EXIT),
                    ]
                ],
                state="select_account",
            )

        rows: List[List[Dict[str, str]]] = []
        for entry in accounts:
            alias, label = _account_option_parts(entry)
            if not alias or not label:
                continue
            rows.append([_button_row(label, f"account:{alias}")])
        rows.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        return Screen(
            text=(
                "Trade\n\n"
                f"Exchange: {exchange}\n\n"
                "Select Account:"
            ),
            buttons=rows,
            state="select_account",
        )

    def _handle_select_account(
        self,
        chat_key: Tuple[Any, ...],
        suffix: str,
    ) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            state.exchange = None
            return self._render_select_exchange(chat_key)
        if not suffix.startswith("account:"):
            return self._render_select_account(chat_key)
        alias = suffix[len("account:"):].strip()
        exchange = state.exchange or ""
        valid_aliases = {
            parsed_alias
            for parsed_alias, _label in (_account_option_parts(entry) for entry in self._desk.list_accounts(exchange))
            if parsed_alias
        }
        if alias not in valid_aliases:
            return self._render_select_account(chat_key)
        state.account = alias
        return self._render_action(chat_key)

    # -- action screen ---------------------------------------------------

    def _render_action(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "action"
        rows: List[List[Dict[str, str]]] = []
        # Two columns of action buttons.
        actions = list(GENERIC_ACTIONS)
        for i in range(0, len(actions), 2):
            row = [
                _button_row(
                    GENERIC_ACTION_LABELS[actions[i]],
                    f"action:{actions[i]}",
                )
            ]
            if i + 1 < len(actions):
                row.append(
                    _button_row(
                        GENERIC_ACTION_LABELS[actions[i + 1]],
                        f"action:{actions[i + 1]}",
                    )
                )
            rows.append(row)
        if state.exchange == "aftermath" and isinstance(state.ladder.get("incomplete"), dict):
            incomplete = state.ladder.get("incomplete") or {}
            if not _aftermath_ladder_fully_complete(incomplete):
                rows.append([_button_row(*BUTTON_LADDER_INSPECT)])
        rows.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        return Screen(
            text=(
                "Trade\n\n"
                f"Exchange: {state.exchange}\n"
                f"Account: {state.account}\n"
            ),
            buttons=rows,
            state="action",
        )

    def _handle_action(
        self,
        chat_key: Tuple[Any, ...],
        suffix: str,
    ) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            state.account = None
            return self._render_select_account(chat_key)
        if suffix == "inspect" and state.exchange == "aftermath":
            return self._render_aftermath_incomplete_ladder(chat_key)
        if suffix == "resume" and state.exchange == "aftermath":
            return self._render_aftermath_resume_confirm(chat_key)
        if suffix.startswith("resume_confirm:") and state.exchange == "aftermath":
            return self._handle_ladder_confirm(chat_key, suffix)
        if not suffix.startswith("action:"):
            return self._render_action(chat_key)
        action = suffix[len("action:"):].strip()
        if action not in GENERIC_ACTIONS:
            return self._render_action(chat_key)

        if action == "balance":
            return self._render_balance(chat_key, refresh=False)
        if action == "positions_orders":
            return self._render_positions_orders(chat_key, refresh=False)
        if action == "positions_management":
            return self._render_positions_management(chat_key, refresh=False)
        if action == "new_order":
            return self._render_new_order(chat_key)
        if action == "cancel_orders":
            return self._render_cancel_orders(chat_key, refresh=False)
        if action == "ladder":
            return self._render_ladder(chat_key)

        # Generic empty-state screen for unimplemented actions.
        return Screen(
            text=(
                "Trade\n\n"
                f"Exchange: {state.exchange}\n"
                f"Account: {state.account}\n\n"
                "Not implemented yet."
            ),
            buttons=[
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]
            ],
            state="action",
        )

    # -- Trade 2.0: instrument resolution + priced picker (once) --------

    def _agent_capabilities(self, exchange: Optional[str]) -> List[str]:
        """Return desk capabilities for ``exchange``, or ``[]``."""
        if not exchange:
            return []
        caps_fn = getattr(self._desk, "capabilities", None)
        if not callable(caps_fn):
            return []
        try:
            caps = caps_fn(exchange) or []
        except Exception:  # noqa: BLE001
            return []
        if not isinstance(caps, list):
            return []
        return [c for c in caps if isinstance(c, str)]

    def _agent_supports_resolve(self, exchange: Optional[str]) -> bool:
        """True when the exchange agent advertises ``resolve_instrument``."""
        return "resolve_instrument" in self._agent_capabilities(exchange)

    def _agent_supports_list_instruments(self, exchange: Optional[str]) -> bool:
        return "list_instruments" in self._agent_capabilities(exchange)

    def _agent_supports_market_order(self, exchange: Optional[str]) -> bool:
        return "market_order" in self._agent_capabilities(exchange)

    def _agent_supports_market_price(self, exchange: Optional[str]) -> bool:
        return "market_price" in self._agent_capabilities(exchange)

    def _agent_supports_instrument_lookup(self, exchange: Optional[str]) -> bool:
        """True when resolve and/or catalog listing is available."""
        caps = self._agent_capabilities(exchange)
        return "resolve_instrument" in caps or "list_instruments" in caps

    def _instrument_lookup_capabilities(
        self, exchange: Optional[str]
    ) -> Tuple[List[str], Optional[Tuple[str, str]]]:
        """Read lookup capabilities while preserving discovery failures."""
        if not exchange:
            return [], None
        caps_fn = getattr(self._desk, "capabilities", None)
        if not callable(caps_fn):
            return [], None
        try:
            caps = caps_fn(exchange) or []
        except Exception as exc:  # noqa: BLE001
            return [], ("AGENT_EXCEPTION", str(exc) or "Capability lookup failed.")
        if not isinstance(caps, list):
            return [], (
                "INVALID_AGENT_RESPONSE",
                "Instrument capability lookup returned an invalid response.",
            )
        return [c for c in caps if isinstance(c, str)], None

    def _call_resolve_instrument(
        self,
        exchange: str,
        account: str,
        symbol: str,
    ) -> CanonicalResponse:
        """Dispatch once through TradeDesk to the agent's existing resolver."""
        return self._desk.execute(
            {
                "operation": "resolve_instrument",
                "exchange": exchange,
                "account": account,
                "symbol": symbol,
            }
        )

    def _call_list_instruments(
        self, exchange: str, account: str
    ) -> List[Dict[str, Any]]:
        """Read venue catalog via ``list_instruments`` (empty on failure)."""
        try:
            response = self._desk.execute(
                {
                    "operation": "list_instruments",
                    "exchange": exchange,
                    "account": account,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("list_instruments failed: %s", exc)
            return []
        if not getattr(response, "success", False):
            return []
        data = getattr(response, "data", None)
        if not isinstance(data, dict):
            return []
        records = data.get("instruments")
        if not isinstance(records, list):
            return []
        out: List[Dict[str, Any]] = []
        for item in records:
            if isinstance(item, dict):
                out.append(item)
        return out

    def _call_market_price(
        self, exchange: str, account: str, symbol: str
    ) -> Optional[str]:
        """Best-effort mark/last price string; ``None`` when unavailable."""
        if not self._agent_supports_market_price(exchange):
            return None
        try:
            response = self._desk.execute(
                {
                    "operation": "market_price",
                    "exchange": exchange,
                    "account": account,
                    "symbol": symbol,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("market_price(%s) failed: %s", symbol, exc)
            return None
        if not getattr(response, "success", False):
            return None
        candidates: List[Any] = []
        mp_obj = getattr(response, "market_price", None)
        if mp_obj is not None:
            if isinstance(mp_obj, dict):
                candidates.extend(
                    [
                        mp_obj.get("mark_price"),
                        mp_obj.get("price"),
                        mp_obj.get("last_external_price"),
                    ]
                )
            else:
                candidates.extend(
                    [
                        getattr(mp_obj, "mark_price", None),
                        getattr(mp_obj, "price", None),
                        getattr(mp_obj, "last_external_price", None),
                    ]
                )
        data = getattr(response, "data", None)
        if isinstance(data, dict):
            candidates.extend(
                [data.get("mark_price"), data.get("price"), data.get("mark")]
            )
        for raw in candidates:
            if raw is None:
                continue
            text = str(raw).strip()
            if not text:
                continue
            try:
                dec = Decimal(text)
            except Exception:  # noqa: BLE001
                continue
            if dec.is_finite() and dec > 0:
                return format(dec.normalize(), "f")
        return None

    def _candidate_symbol(self, item: Any) -> str:
        if isinstance(item, dict):
            return str(
                item.get("symbol")
                or item.get("instrument")
                or item.get("market")
                or ""
            ).strip()
        return str(item or "").strip()

    # Concept groups expand free-text (OIL, GOLD, …) into catalog tokens.
    # Matching still requires the venue catalog to contain the market —
    # these never invent an instrument id.
    _CONCEPT_GROUPS: Tuple[frozenset, ...] = (
        frozenset({"GOLD", "XAU", "XAUUSD", "XAUUSDT", "XAUUST"}),
        frozenset({"SILVER", "XAG", "XAGUSD", "XAGUSDT"}),
        frozenset({"OIL", "WTI", "BRENT", "CRUDE", "CL", "OILUSD", "CRUDEOIL"}),
        frozenset({"NATGAS", "NG", "GAS", "HENRY", "NATGASUSD"}),
        frozenset({"BTC", "BITCOIN", "XBT", "BTCUSD", "BTCUSDT"}),
        frozenset({"ETH", "ETHEREUM", "ETHER", "ETHUSD", "ETHUSDT"}),
        frozenset({"SOL", "SOLANA", "SOLUSD", "SOLUSDT"}),
    )
    _QUOTE_NOISE = frozenset(
        {"USD", "USDT", "USDC", "PERP", "P", "USDTM", "USDCM"}
    )

    def _tokenize_instrument(self, text: str) -> List[str]:
        raw = str(text or "").strip().upper()
        if not raw:
            return []
        parts = [p for p in re.split(r"[^A-Z0-9]+", raw) if p]
        out: List[str] = []
        for p in parts:
            if p in self._QUOTE_NOISE:
                continue
            out.append(p)
            # Peel trailing quote suffixes stuck to a base (WTIUSD → WTI).
            for suffix in ("USDT", "USDC", "USD", "PERP"):
                if p.endswith(suffix) and len(p) > len(suffix):
                    base = p[: -len(suffix)]
                    if base and base not in out:
                        out.append(base)
        return out

    def _symbol_search_hints(self, requested: str) -> List[str]:
        """Expand user text into catalog search tokens (never venue ids)."""
        raw = str(requested or "").strip().upper()
        if not raw:
            return []
        hints: List[str] = [raw]
        hints.extend(self._tokenize_instrument(raw))
        for suffix in ("USDT", "USDC", "USD", "PERP"):
            if raw.endswith(suffix) and len(raw) > len(suffix):
                prefix = raw[: -len(suffix)]
                if prefix and prefix not in hints:
                    hints.append(prefix)
        # Expand concept groups (OIL → WTI/BRENT/CRUDE, GOLD → XAU, …).
        expanded: List[str] = []
        for seed in list(hints):
            for group in self._CONCEPT_GROUPS:
                if seed in group:
                    for token in group:
                        if token not in hints and token not in expanded:
                            expanded.append(token)
        hints.extend(expanded)
        # De-dupe preserve order.
        seen: set[str] = set()
        out: List[str] = []
        for h in hints:
            if h and h not in seen:
                seen.add(h)
                out.append(h)
        return out

    def _rank_catalog_candidates(
        self, catalog: List[Dict[str, Any]], requested: str
    ) -> List[Dict[str, Any]]:
        """Rank venue catalog rows against free-text ``requested``.

        Strategy:
        1. Score each catalog row with exact / concept-token /
           field-substring / SequenceMatcher signals.
        2. If nothing scores, still return the closest fuzzy top-N so the
           user can pick (never invent symbols outside the catalog).
        """
        if not catalog:
            return []

        req = str(requested or "").strip().upper()
        hints = self._symbol_search_hints(req)
        hint_set = {h.upper() for h in hints}
        scored: List[Tuple[int, float, str, Dict[str, Any]]] = []

        for raw in catalog:
            if not isinstance(raw, dict):
                continue
            sym = self._candidate_symbol(raw)
            if not sym:
                continue
            up = sym.upper()
            base = str(raw.get("base") or "").strip().upper()
            display = str(
                raw.get("display_name") or raw.get("displayName") or ""
            ).strip().upper()
            desc = str(
                raw.get("description")
                or raw.get("long_name")
                or raw.get("longName")
                or ""
            ).strip().upper()
            tokens = set(self._tokenize_instrument(up))
            if base:
                tokens.update(self._tokenize_instrument(base))
            if display:
                tokens.update(self._tokenize_instrument(display))
            if desc:
                tokens.update(self._tokenize_instrument(desc))

            score = 0
            if up == req:
                score += 100
            if base and base == req:
                score += 80
            # Concept / hint token hits on instrument tokens.
            overlap = tokens & hint_set
            if overlap:
                score += 90 if any(t == req or t in hint_set for t in overlap) else 60
                # Prefer more specific token hits.
                if any(len(t) >= 3 and t in tokens for t in hint_set):
                    score += 10
            # Substring presence in fields.
            blob = " ".join(x for x in (up, base, display, desc) if x)
            for h in hint_set:
                if len(h) >= 2 and h in blob:
                    score += 25
                    break
            # Fuzzy similarity against symbol / base / tokens.
            best_ratio = 0.0
            for cand_txt in (up, base, display, *tokens):
                if not cand_txt:
                    continue
                r = SequenceMatcher(None, req, cand_txt).ratio()
                if r > best_ratio:
                    best_ratio = r
                for h in hint_set:
                    if h == req:
                        continue
                    r2 = SequenceMatcher(None, h, cand_txt).ratio()
                    if r2 > best_ratio:
                        best_ratio = r2
            if best_ratio >= 0.75:
                score += 40
            elif best_ratio >= 0.55:
                score += 20
            elif best_ratio >= 0.4:
                score += 8

            entry = {
                "symbol": sym,
                "display_name": str(
                    raw.get("display_name") or raw.get("displayName") or ""
                ).strip(),
                "score": score,
                "fuzzy": round(best_ratio, 3),
            }
            if raw.get("price") is not None:
                entry["price"] = str(raw.get("price"))
            scored.append((score, best_ratio, up, entry))

        # Prefer positive semantic scores; drop weak fuzzy noise.
        positive = [t for t in scored if t[0] > 0]
        positive.sort(key=lambda t: (-t[0], -t[1], t[2]))
        if positive:
            best = positive[0][0]
            # Keep strong hits (exact/concept/substring). Require either a
            # solid score floor or proximity to the best match so weak
            # SequenceMatcher noise (OIL≈ETH) does not appear as a pick.
            floor = 40 if best >= 40 else max(15, int(best * 0.5))
            keep = [
                t
                for t in positive
                if t[0] >= floor or (t[0] >= 25 and t[1] >= 0.7)
            ]
            if not keep:
                keep = positive[: min(3, len(positive))]
            return [t[3] for t in keep]

        # No semantic hit — still offer closest catalog rows by fuzzy ratio.
        fuzzy = [t for t in scored if t[1] >= 0.45]
        fuzzy.sort(key=lambda t: (-t[1], t[2]))
        out_fuzzy: List[Dict[str, Any]] = []
        for _score, ratio, _up, entry in fuzzy[:_INSTRUMENT_PICK_MAX]:
            row = dict(entry)
            row["score"] = max(1, int(ratio * 100))
            out_fuzzy.append(row)
        return out_fuzzy

    def _enrich_candidate_prices(
        self,
        exchange: str,
        account: str,
        candidates: List[Dict[str, Any]],
        *,
        limit: int = _INSTRUMENT_PICK_MAX,
    ) -> List[Dict[str, Any]]:
        """Attach market prices to the top ``limit`` candidates (best-effort)."""
        out: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for item in candidates:
            sym = self._candidate_symbol(item)
            if not sym:
                continue
            key = sym.upper()
            if key in seen:
                continue
            seen.add(key)
            entry = dict(item) if isinstance(item, dict) else {"symbol": sym}
            entry["symbol"] = sym
            if not entry.get("price") and self._agent_supports_market_price(exchange):
                price = self._call_market_price(exchange, account, sym)
                if price:
                    entry["price"] = price
            out.append(entry)
            if len(out) >= limit:
                break
        return out

    def _build_priced_candidates(
        self,
        exchange: str,
        account: str,
        requested: str,
        *,
        primary_native: Optional[str] = None,
        agent_candidates: Optional[List[Any]] = None,
        capabilities: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Delegate to shared picker (identical candidates for WebTrade)."""
        from plugins.trade.instrument_picker import (
            INSTRUMENT_PICK_MAX_TELEGRAM,
            build_priced_candidates,
        )

        return build_priced_candidates(
            self._desk,
            exchange,
            account,
            requested,
            primary_native=primary_native,
            agent_candidates=agent_candidates,
            limit=INSTRUMENT_PICK_MAX_TELEGRAM,
            capabilities=(
                list(capabilities)
                if capabilities is not None
                else self._agent_capabilities(exchange)
            ),
        )

    def _instrument_button_label(self, entry: Dict[str, Any]) -> str:
        sym = self._candidate_symbol(entry) or "?"
        bid = entry.get("bid")
        ask = entry.get("ask")
        contract = entry.get("contract_size")
        if bid not in (None, "") and ask not in (None, ""):
            label = f"{sym}  {_comma_format(bid)}/{_comma_format(ask)}"
        else:
            price = entry.get("price")
            if price is None or str(price).strip() == "":
                label = sym
            else:
                label = f"{sym} · {_comma_format(price)}"
        if contract not in (None, ""):
            label = f"{label}  csz {contract}"
        return label

    def _commit_native_symbol(self, chat_key: Tuple[Any, ...], native: str) -> None:
        """Store the exchange-native instrument for all downstream /trade ops."""
        state = self._state_for(chat_key)
        native_sym = str(native or "").strip()
        state.symbol = native_sym
        if state.flow == "ladder":
            state.ladder["symbol"] = native_sym
        else:
            state.order["symbol"] = native_sym

    def _continue_after_symbol(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        if state.flow == "ladder":
            return self._render_ladder_side(chat_key)
        return self._render_new_order_side(chat_key)

    def _symbol_chooser_screen(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        if state.flow == "ladder":
            return self._render_ladder_symbol(chat_key)
        return self._render_new_order(chat_key)

    def _flow_title(self, chat_key: Tuple[Any, ...]) -> str:
        return "Ladder" if self._state_for(chat_key).flow == "ladder" else "New Order"

    def _extract_resolved_native(self, response: CanonicalResponse) -> Optional[str]:
        inst = getattr(response, "instrument", None)
        if inst is None:
            return None
        if isinstance(inst, dict):
            sym = str(inst.get("symbol") or "").strip()
        else:
            sym = str(getattr(inst, "symbol", "") or "").strip()
        return sym or None

    def _instrument_payload(self, response: CanonicalResponse) -> Dict[str, Any]:
        inst = getattr(response, "instrument", None)
        if inst is None:
            return {}
        if hasattr(inst, "to_dict") and callable(inst.to_dict):
            try:
                data = inst.to_dict()
                if isinstance(data, dict):
                    payload = dict(data)
                    extra = getattr(response, "data", None)
                    if isinstance(extra, dict):
                        for key in (
                            "contract_size",
                            "volume_min",
                            "volume_max",
                            "volume_limit",
                            "volume_step",
                            "currency_base",
                            "tick_size",
                            "digits",
                        ):
                            if extra.get(key) not in (None, ""):
                                payload.setdefault(key, extra.get(key))
                    return payload
            except Exception:  # noqa: BLE001
                pass
        if isinstance(inst, dict):
            return dict(inst)
        return {
            "symbol": str(getattr(inst, "symbol", "") or "").strip(),
            "requested_symbol": str(getattr(inst, "requested_symbol", "") or "").strip(),
            "display_name": str(getattr(inst, "display_name", "") or "").strip(),
        }

    def _apply_entered_instrument(
        self,
        chat_key: Tuple[Any, ...],
        entered: str,
        *,
        manual_native: bool = False,
    ) -> Screen:
        """Resolve once at the earliest common point (exchange+account+symbol).

        - No resolve/list capability → legacy pass-through.
        - ``manual_native`` (Other path) → store typed value as-is, no resolve.
        - Resolver and/or catalog → priced instrument buttons + Other...
        - User must pick a button (never auto-guess on ambiguity).
        - After pick, continue New Order / Ladder params; confirm still
          dispatches ``new_order`` / ``ladder`` via the exchange agent API.
        """
        state = self._state_for(chat_key)
        raw = str(entered or "").strip()
        if not raw:
            title = self._flow_title(chat_key)
            state.state = "awaiting_symbol"
            return Screen(
                text=(
                    f"{title}\n\n"
                    "Enter another symbol:\n\n"
                    "Instrument not found."
                ),
                buttons=[
                    [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
                ],
                state="awaiting_symbol",
            )

        requested = raw.upper()
        state.requested_symbol = requested
        state.resolved_instrument = None
        state.instrument_candidates = []

        if manual_native:
            self._commit_native_symbol(chat_key, requested)
            return self._continue_after_symbol(chat_key)

        exchange = str(state.exchange or "").strip()
        account = str(state.account or "").strip()
        lookup_caps, capability_error = self._instrument_lookup_capabilities(exchange)
        if capability_error is not None:
            error_code, error_message = capability_error
            state.resolved_instrument = {
                "requested_symbol": requested,
                "error_code": error_code,
                "error_message": error_message,
                "lookup_data": {
                    "status": "unavailable",
                    "lookup_performed": False,
                },
                "candidates": [],
            }
            return self._render_instrument_unresolved(chat_key)
        if not exchange or not account or not (
            "resolve_instrument" in lookup_caps or "list_instruments" in lookup_caps
        ):
            # No resolver/catalog — keep legacy /trade pass-through.
            self._commit_native_symbol(chat_key, requested)
            return self._continue_after_symbol(chat_key)

        primary_native: Optional[str] = None
        payload: Dict[str, Any] = {"requested_symbol": requested}
        agent_error_candidates: List[Any] = []
        resolve_error_code: Optional[str] = None
        resolve_error_message: Optional[str] = None
        resolve_data: Any = None
        response: Any = None

        if "resolve_instrument" in lookup_caps:
            try:
                response = self._call_resolve_instrument(exchange, account, requested)
            except Exception as exc:  # noqa: BLE001
                logger.warning("resolve_instrument failed: %s", exc)
                resolve_error_code = "AGENT_EXCEPTION"
                resolve_error_message = str(exc)
                response = None
            if response is not None:
                if getattr(response, "success", False):
                    primary_native = self._extract_resolved_native(response)
                    if primary_native:
                        payload = self._instrument_payload(response)
                        payload["requested_symbol"] = requested
                        payload["symbol"] = primary_native
                    else:
                        resolve_error_code = "INSTRUMENT_NOT_FOUND"
                        resolve_error_message = "Instrument not found."
                else:
                    err = getattr(response, "error", None)
                    resolve_error_code = str(
                        getattr(err, "code", "") or "INSTRUMENT_NOT_FOUND"
                    )
                    resolve_error_message = str(
                        getattr(err, "message", "") or "Instrument not found."
                    )
                    data = getattr(response, "data", None)
                    resolve_data = data
                    if isinstance(data, dict):
                        raw_cands = data.get("candidates")
                        if isinstance(raw_cands, list):
                            agent_error_candidates = list(raw_cands)

        from plugins.trade.instrument_picker import is_instrument_lookup_unavailable

        lookup_unavailable = is_instrument_lookup_unavailable(
            resolve_error_code, resolve_data
        )

        if str(exchange).strip().lower() == "mt5":
            # MT5 resolves against the broker's own Market Watch names. Keep
            # the broker symbol verbatim and surface contract metadata so the
            # wizard can size LIMIT orders without inventing a ticker.
            mt5_data = resolve_data
            if mt5_data is None and response is not None:
                mt5_data = getattr(response, "data", None)
            if primary_native:
                cand = {
                    "symbol": primary_native,
                    "native_symbol": primary_native,
                }
                if isinstance(mt5_data, dict):
                    for key in (
                        "bid",
                        "ask",
                        "price",
                        "contract_size",
                        "volume_step",
                        "volume_min",
                        "tick_size",
                        "currency_base",
                    ):
                        if mt5_data.get(key) not in (None, ""):
                            cand[key] = mt5_data.get(key)
                    raw_cands = mt5_data.get("candidates")
                    if isinstance(raw_cands, list) and raw_cands:
                        mt5_candidates = []
                        for item in raw_cands:
                            if isinstance(item, dict) and self._candidate_symbol(item):
                                mt5_candidates.append(dict(item))
                            elif str(item or "").strip():
                                mt5_candidates.append({"symbol": str(item).strip()})
                    else:
                        mt5_candidates = [cand]
                else:
                    mt5_candidates = [cand]
                if response is not None and getattr(response, "success", False):
                    payload = self._instrument_payload(response)
                payload["requested_symbol"] = requested
                payload["symbol"] = primary_native
                if isinstance(mt5_data, dict):
                    for key, value in mt5_data.items():
                        if key != "candidates" and key not in payload:
                            payload[key] = value
                state.resolved_instrument = payload
                state.instrument_candidates = list(mt5_candidates)
                return self._render_instrument_confirm(chat_key)
            mt5_candidates = []
            for item in agent_error_candidates:
                if isinstance(item, dict):
                    sym = self._candidate_symbol(item)
                    if sym:
                        mt5_candidates.append(dict(item))
                elif str(item or "").strip():
                    mt5_candidates.append({"symbol": str(item).strip()})
            if mt5_candidates:
                state.instrument_candidates = list(mt5_candidates)
                state.resolved_instrument = {
                    "requested_symbol": requested,
                    "symbol": self._candidate_symbol(mt5_candidates[0]),
                    "candidates": mt5_candidates,
                }
                return self._render_instrument_confirm(chat_key)
            state.resolved_instrument = {
                "requested_symbol": requested,
                "error_code": resolve_error_code or "INSTRUMENT_NOT_FOUND",
                "error_message": resolve_error_message or "Instrument not found.",
                "lookup_data": resolve_data,
                "candidates": [],
            }
            return self._render_instrument_unresolved(chat_key)

        candidates = []
        if not lookup_unavailable:
            candidates = self._build_priced_candidates(
                exchange,
                account,
                requested,
                primary_native=primary_native,
                agent_candidates=agent_error_candidates,
                capabilities=lookup_caps,
            )
        state.instrument_candidates = list(candidates)

        if candidates:
            if primary_native:
                payload["symbol"] = primary_native
            else:
                # Catalog-only hit — stage first candidate as default Agree target.
                payload["symbol"] = self._candidate_symbol(candidates[0])
            payload["candidates"] = candidates
            state.resolved_instrument = payload
            return self._render_instrument_confirm(chat_key)

        state.resolved_instrument = {
            "requested_symbol": requested,
            "error_code": resolve_error_code or "INSTRUMENT_NOT_FOUND",
            "error_message": resolve_error_message or "Instrument not found.",
            "lookup_data": resolve_data,
            "candidates": [],
        }
        return self._render_instrument_unresolved(chat_key)

    def _render_instrument_confirm(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "instrument_confirm"
        info = state.resolved_instrument or {}
        source = str(state.requested_symbol or info.get("requested_symbol") or "").strip()
        candidates = list(state.instrument_candidates or info.get("candidates") or [])
        if candidates and not state.instrument_candidates:
            state.instrument_candidates = list(candidates)
        title = self._flow_title(chat_key)
        lines = [
            f"{title}",
            "",
            "Select Instrument",
            f"Source: {source}",
        ]
        if candidates:
            lines.append("")
            for idx, entry in enumerate(candidates[:_INSTRUMENT_PICK_MAX], start=1):
                if not isinstance(entry, dict):
                    entry = {"symbol": self._candidate_symbol(entry)}
                sym = self._candidate_symbol(entry)
                price = entry.get("price")
                if price is not None and str(price).strip() != "":
                    extra = f"  ·  {_comma_format(price)}"
                else:
                    extra = ""
                bid = entry.get("bid")
                ask = entry.get("ask")
                contract = entry.get("contract_size")
                if bid not in (None, "") and ask not in (None, ""):
                    extra = f"  bid {_comma_format(bid)}  ask {_comma_format(ask)}"
                if contract not in (None, ""):
                    extra += f"  csz {contract}"
                lines.append(f"{idx}. {sym}{extra}")
        else:
            resolved = str(info.get("symbol") or "").strip()
            if resolved:
                lines.extend(["", f"Resolved: {resolved}"])

        buttons: List[List[Dict[str, str]]] = []
        if candidates:
            for idx, entry in enumerate(candidates[:_INSTRUMENT_PICK_MAX]):
                if not isinstance(entry, dict):
                    entry = {"symbol": self._candidate_symbol(entry)}
                buttons.append(
                    [
                        _button_row(
                            self._instrument_button_label(entry),
                            f"resolve:pick:{idx}",
                        )
                    ]
                )
        else:
            # Fallback: Agree on staged resolved id (legacy single-match).
            buttons.append(
                [_button_row(*BUTTON_RESOLVE_AGREE), _button_row(*BUTTON_RESOLVE_OTHER)]
            )
        if candidates:
            buttons.append([_button_row(*BUTTON_RESOLVE_OTHER)])
        buttons.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        return Screen(
            text="\n".join(lines),
            buttons=buttons,
            state="instrument_confirm",
        )

    def _render_instrument_unresolved(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "instrument_unresolved"
        info = state.resolved_instrument or {}
        source = str(state.requested_symbol or info.get("requested_symbol") or "").strip()
        code = str(info.get("error_code") or "INSTRUMENT_NOT_FOUND")
        message = str(info.get("error_message") or "Instrument not found.")
        from plugins.trade.instrument_picker import is_instrument_lookup_unavailable

        resolution = (
            "lookup unavailable"
            if is_instrument_lookup_unavailable(code, info.get("lookup_data"))
            else "not found"
        )
        candidates = list(state.instrument_candidates or info.get("candidates") or [])
        title = self._flow_title(chat_key)
        lines = [
            f"{title}",
            "",
            "Instrument Resolution",
            f"Source: {source}",
            f"Resolved: ({resolution})",
            "",
            message,
            f"({code})",
        ]
        buttons: List[List[Dict[str, str]]] = []
        # Prefer clickable similar instruments when we have them.
        clickable = [c for c in candidates if self._candidate_symbol(c)]
        if clickable:
            state.instrument_candidates = [
                c if isinstance(c, dict) else {"symbol": self._candidate_symbol(c)}
                for c in clickable[:_INSTRUMENT_PICK_MAX]
            ]
            lines.append("")
            lines.append("Similar instruments:")
            for idx, entry in enumerate(state.instrument_candidates, start=1):
                label = self._instrument_button_label(entry)
                lines.append(f"{idx}. {self._candidate_symbol(entry)}")
                buttons.append(
                    [_button_row(label, f"resolve:pick:{idx - 1}")]
                )
            buttons.append(
                [
                    _button_row(*BUTTON_RESOLVE_RETRY),
                    _button_row(*BUTTON_RESOLVE_OTHER),
                ]
            )
        else:
            if isinstance(candidates, list) and candidates:
                lines.append("")
                lines.append("Candidates:")
                for item in candidates[:8]:
                    label = self._candidate_symbol(item)
                    if label:
                        lines.append(f"• {label}")
            buttons.append(
                [
                    _button_row(*BUTTON_RESOLVE_RETRY),
                    _button_row(*BUTTON_RESOLVE_OTHER),
                ]
            )
        buttons.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        return Screen(
            text="\n".join(lines),
            buttons=buttons,
            state="instrument_unresolved",
        )

    def _render_awaiting_native_symbol(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_native_symbol"
        title = self._flow_title(chat_key)
        source = str(state.requested_symbol or "").strip()
        extra = f"\nSource: {source}" if source else ""
        return Screen(
            text=(
                f"{title}\n\n"
                "Enter the exchange-native instrument:"
                f"{extra}"
            ),
            buttons=[
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="awaiting_native_symbol",
        )

    def _pick_instrument_candidate(
        self, chat_key: Tuple[Any, ...], index: int
    ) -> Screen:
        state = self._state_for(chat_key)
        candidates = list(state.instrument_candidates or [])
        if index < 0 or index >= len(candidates):
            if state.resolved_instrument and state.resolved_instrument.get("symbol"):
                return self._render_instrument_confirm(chat_key)
            return self._render_instrument_unresolved(chat_key)
        entry = candidates[index]
        native = self._candidate_symbol(entry)
        if not native:
            return self._render_instrument_unresolved(chat_key)
        info = dict(state.resolved_instrument or {})
        info["symbol"] = native
        if isinstance(entry, dict):
            for key, value in entry.items():
                if value not in (None, "") and key != "candidates":
                    info[key] = value
        state.resolved_instrument = info
        if self._is_mt5(state) and isinstance(entry, dict):
            if state.flow == "ladder":
                for key in ("contract_size", "volume_step", "bid", "ask", "tick_size"):
                    if entry.get(key) not in (None, ""):
                        state.ladder[key] = entry.get(key)
            else:
                for key in ("bid", "ask"):
                    if entry.get(key) not in (None, ""):
                        state.order[key] = str(entry.get(key))
        self._commit_native_symbol(chat_key, native)
        return self._continue_after_symbol(chat_key)

    def _handle_instrument_confirm(
        self, chat_key: Tuple[Any, ...], suffix: str
    ) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "back":
            state.resolved_instrument = None
            state.instrument_candidates = []
            state.symbol = None
            return self._symbol_chooser_screen(chat_key)
        if suffix.startswith("resolve:pick:"):
            raw_idx = suffix[len("resolve:pick:") :].strip()
            try:
                idx = int(raw_idx)
            except ValueError:
                return self._render_instrument_confirm(chat_key)
            return self._pick_instrument_candidate(chat_key, idx)
        if suffix == "resolve:agree":
            # Legacy Agree: first candidate, else staged resolved symbol.
            if state.instrument_candidates:
                return self._pick_instrument_candidate(chat_key, 0)
            info = state.resolved_instrument or {}
            native = str(info.get("symbol") or "").strip()
            if not native:
                return self._render_instrument_unresolved(chat_key)
            self._commit_native_symbol(chat_key, native)
            return self._continue_after_symbol(chat_key)
        if suffix == "resolve:other":
            return self._render_awaiting_native_symbol(chat_key)
        return self._render_instrument_confirm(chat_key)

    def _handle_instrument_unresolved(
        self, chat_key: Tuple[Any, ...], suffix: str
    ) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "back":
            state.resolved_instrument = None
            state.instrument_candidates = []
            state.symbol = None
            return self._symbol_chooser_screen(chat_key)
        if suffix.startswith("resolve:pick:"):
            raw_idx = suffix[len("resolve:pick:") :].strip()
            try:
                idx = int(raw_idx)
            except ValueError:
                return self._render_instrument_unresolved(chat_key)
            return self._pick_instrument_candidate(chat_key, idx)
        if suffix == "resolve:retry":
            requested = str(state.requested_symbol or "").strip()
            if not requested:
                return self._symbol_chooser_screen(chat_key)
            return self._apply_entered_instrument(chat_key, requested)
        if suffix == "resolve:other":
            return self._render_awaiting_native_symbol(chat_key)
        return self._render_instrument_unresolved(chat_key)

    def _handle_awaiting_native_symbol(
        self, chat_key: Tuple[Any, ...], text: str
    ) -> Screen:
        native = (text or "").strip()
        if not native:
            return self._render_awaiting_native_symbol(chat_key)
        state = self._state_for(chat_key)
        exchange = str(state.exchange or "").strip()
        # Prefer agent resolve/catalog when available so aliases like
        # GOLD → XAU still surface a pickable venue id. Only fall back
        # to a raw as-is commit when the exchange has no lookup ops.
        if self._agent_supports_instrument_lookup(exchange):
            return self._apply_entered_instrument(
                chat_key, native, manual_native=False
            )
        # Legacy / no-resolve desks: operator-supplied value as-is.
        return self._apply_entered_instrument(
            chat_key, native, manual_native=True
        )

    def _handle_awaiting_native_symbol_callback(
        self, chat_key: Tuple[Any, ...], suffix: str
    ) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "back":
            info = state.resolved_instrument or {}
            if state.instrument_candidates or info.get("symbol"):
                return self._render_instrument_confirm(chat_key)
            if info.get("error_code"):
                return self._render_instrument_unresolved(chat_key)
            return self._symbol_chooser_screen(chat_key)
        return self._render_awaiting_native_symbol(chat_key)

    # -- new order symbol selection -------------------------------------

    def _render_new_order(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "new_order"
        state.flow = "new_order"
        state.symbol = None
        state.requested_symbol = None
        state.resolved_instrument = None
        state.instrument_candidates = []
        state.order.clear()
        state.ladder.clear()
        return Screen(
            text=(
                "New Order\n\n"
                "Select Symbol:"
            ),
            buttons=[
                [_button_row(*BUTTON_SYMBOL_BTC), _button_row(*BUTTON_SYMBOL_ETH)],
                [_button_row(*BUTTON_SYMBOL_HYPE), _button_row(*BUTTON_SYMBOL_SOL)],
                [_button_row(*BUTTON_OTHER_SYMBOL)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="new_order",
        )

    def _render_new_order_awaiting_symbol(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_symbol"
        state.flow = "new_order"
        state.symbol = None
        state.resolved_instrument = None
        return Screen(
            text=(
                "New Order\n\n"
                "Enter Symbol:"
            ),
            buttons=[
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="awaiting_symbol",
        )

    def _render_new_order_side(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "new_order_side"
        state.flow = "new_order"
        symbol = self._new_order_symbol_line(state)
        exchange = state.exchange or ""
        account = state.account or ""
        quote = "\n".join(self._mt5_live_quote_lines(state))
        extra = f"{quote}\n\n" if quote else ""
        return Screen(
            text=(
                "New Order\n\n"
                f"Exchange: {self._exchange_display(exchange)}\n"
                f"Account: {account}\n"
                f"Symbol: {symbol}\n"
                f"{extra}"
                "Select Side:"
            ),
            buttons=[
                [_button_row(*BUTTON_NEW_ORDER_BUY), _button_row(*BUTTON_NEW_ORDER_SELL)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="new_order_side",
        )

    def _handle_new_order(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            return self._render_action(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "other":
            return self._render_new_order_awaiting_symbol(chat_key)
        if suffix.startswith("symbol:"):
            symbol = suffix[len("symbol:"):].strip()
            if symbol.lower() == "other":
                return self._render_new_order_awaiting_symbol(chat_key)
            if not symbol:
                return self._render_new_order(chat_key)
            return self._apply_entered_instrument(chat_key, symbol)
        return self._render_new_order(chat_key)

    def _handle_awaiting_symbol(self, chat_key: Tuple[Any, ...], text: str) -> Screen:
        return self._apply_entered_instrument(chat_key, text)

    def _handle_awaiting_symbol_callback(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            if self._state_for(chat_key).flow == "ladder":
                return self._render_ladder_symbol(chat_key)
            return self._render_new_order(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_new_order_awaiting_symbol(chat_key)

    def _decimal_text(self, value: Any) -> Optional[str]:
        try:
            text = str(value).strip().replace(",", "")
            if not text:
                return None
            decimal_value = Decimal(text)
        except Exception:  # noqa: BLE001
            return None
        if decimal_value <= 0:
            return None
        rendered = format(decimal_value, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return rendered or "0"

    def _mt5_live_quote_lines(self, state: WizardState) -> List[str]:
        if not self._is_mt5(state):
            return []
        info = state.resolved_instrument or {}
        bid = state.order.get("bid") or state.ladder.get("bid") or info.get("bid")
        ask = state.order.get("ask") or state.ladder.get("ask") or info.get("ask")
        lines: List[str] = []
        if bid not in (None, "") or ask not in (None, ""):
            parts = []
            if bid not in (None, ""):
                parts.append(f"Bid {_comma_format(bid)}")
            if ask not in (None, ""):
                parts.append(f"Ask {_comma_format(ask)}")
            lines.append("  ".join(parts))
        contract = info.get("contract_size") or state.ladder.get("contract_size")
        if contract not in (None, ""):
            lines.append(f"Contract size: {contract}")
        return lines

    def _is_mt5(self, state: WizardState) -> bool:
        return str(state.exchange or "").strip().lower() == "mt5"

    def _exchange_display(self, exchange: Optional[str]) -> str:
        ex = str(exchange or "").strip()
        if ex.lower() == "mt5":
            return "MT5"
        return (ex[:1].upper() + ex[1:]) if ex else ex

    def _new_order_symbol_line(self, state: WizardState) -> str:
        native = str(state.order.get("symbol") or state.symbol or "").strip()
        requested = str(state.requested_symbol or "").strip()
        if self._is_mt5(state) and requested and native and requested.upper() != native.upper():
            return f"{requested} ({native})"
        return native or requested

    def _mt5_token_code(self, state: WizardState) -> str:
        requested = str(state.requested_symbol or "").strip()
        if requested:
            return requested.upper()
        info = state.resolved_instrument or {}
        base = str(info.get("base") or info.get("currency_base") or "").strip()
        return base.upper() if base else ""

    @staticmethod
    def _mt5_fmt_qty(lots: Any, contract: Any, token: str) -> str:
        try:
            lot_d = Decimal(str(lots))
        except Exception:
            return str(lots)
        lot_txt = format(lot_d.normalize(), "f")
        if "." in lot_txt:
            lot_txt = lot_txt.rstrip("0").rstrip(".") or "0"
        try:
            tok = lot_d * Decimal(str(contract))
            tok_txt = format(tok.normalize(), "f")
            if "." in tok_txt:
                tok_txt = tok_txt.rstrip("0").rstrip(".") or "0"
        except Exception:
            return f"{lot_txt} lots"
        label = str(token or "").strip()
        return f"{lot_txt} lots ({tok_txt} {label})".rstrip()

    def _mt5_existing_directional_lots(self, state: WizardState, native: str, side: str) -> Optional[Decimal]:
        exchange = str(state.exchange or "").strip()
        account = str(state.account or "").strip()
        if not exchange or not account or not native:
            return None
        try:
            response = self._desk.execute(
                {"operation": "positions_orders", "exchange": exchange, "account": account}
            )
        except Exception:
            return None
        if not getattr(response, "success", False):
            return None
        total = Decimal("0")
        want_buy = side == "buy"
        for pos in response.positions or []:
            if str(getattr(pos, "symbol", "") or "") != native:
                continue
            ps = str(getattr(pos, "side", "") or "").lower()
            if want_buy and ps in {"long", "buy"} or ((not want_buy) and ps in {"short", "sell"}):
                try:
                    total += Decimal(str(getattr(pos, "size", "0") or "0"))
                except Exception:
                    pass
        for group in response.order_groups or []:
            if str(getattr(group, "symbol", "") or "") != native:
                continue
            gs = str(getattr(group, "side", "") or "").lower()
            if want_buy and gs == "buy" or ((not want_buy) and gs == "sell"):
                try:
                    total += Decimal(str(getattr(group, "total_size", "0") or "0"))
                except Exception:
                    pass
        return total

    def _mt5_ladder_volume_lines(self, state: WizardState, total_volume: Any, order_count: Any, side: str) -> List[str]:
        info = state.resolved_instrument or {}
        contract = info.get("contract_size") or state.ladder.get("contract_size")
        token = self._mt5_token_code(state)
        lines: List[str] = []
        vmax = info.get("volume_max")
        if vmax not in (None, ""):
            lines.append(f"Max per order: {self._mt5_fmt_qty(vmax, contract or 1, token)}")
        else:
            lines.append("Max per order: unavailable")
        try:
            from plugins.trade.ladder_math import build_ladder_children
            lots_total = Decimal(str(total_volume)) / Decimal(str(contract))
            step = Decimal(str(info.get("volume_step") or "0.01"))
            tick = Decimal(str(info.get("tick_size") or info.get("price_increment") or "0.01"))
            start = Decimal(str(state.ladder.get("start_price") or "0"))
            end = Decimal(str(state.ladder.get("end_price") or "0"))
            count = int(str(order_count or "0"))
            dist = str(state.ladder.get("distribution") or "half_gaussian")
            children, _, _ = build_ladder_children(
                side=side, distribution=dist, order_count=count,
                total_volume=lots_total, start_price=start, end_price=end,
                size_increment=step, price_increment=tick,
            )
            largest = max((Decimal(str(c["size"])) for c in children), default=Decimal("0"))
            lines.append(f"Largest order: {self._mt5_fmt_qty(largest, contract or 1, token)}")
        except Exception:
            pass
        if "volume_limit" not in info:
            lines.append("Cumulative directional limit: unavailable")
        else:
            raw_limit = info.get("volume_limit")
            try:
                vlimit = Decimal(str(raw_limit))
            except Exception:
                vlimit = None
            if vlimit is None:
                lines.append("Cumulative directional limit: unavailable")
            elif vlimit == 0:
                lines.append("Cumulative directional limit: 0 (no cumulative cap)")
            else:
                lines.append(f"Cumulative directional limit: {self._mt5_fmt_qty(vlimit, contract or 1, token)}")
                native = str(state.order.get("symbol") or state.symbol or "").strip()
                existing = self._mt5_existing_directional_lots(state, native, side)
                if existing is None:
                    lines.append("Existing directional volume: unavailable")
                else:
                    lines.append(f"Existing directional volume: {self._mt5_fmt_qty(existing, contract or 1, token)}")
                    try:
                        proposed = Decimal(str(total_volume)) / Decimal(str(contract))
                        projected = existing + proposed
                        remain = vlimit - projected
                        lines.append(f"Projected after ladder: {self._mt5_fmt_qty(projected, contract or 1, token)}")
                        lines.append(f"Remaining capacity: {self._mt5_fmt_qty(remain, contract or 1, token)}")
                    except Exception:
                        pass
        return lines

    def _refresh_mt5_quote(self, state: WizardState) -> None:
        symbol = str(state.order.get("symbol") or state.symbol or "").strip()
        exchange = str(state.exchange or "").strip()
        account = str(state.account or "").strip()
        if not symbol or not exchange or not account:
            return
        try:
            response = self._desk.execute(
                {
                    "operation": "market_price",
                    "exchange": exchange,
                    "account": account,
                    "symbol": symbol,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("mt5 market_price failed: %s", exc)
            return
        if not getattr(response, "success", False):
            return
        data = getattr(response, "data", None)
        bid = ask = None
        if isinstance(data, dict):
            bid = data.get("bid")
            ask = data.get("ask")
        if bid not in (None, ""):
            state.order["bid"] = self._decimal_text(bid) or str(bid).strip()
        if ask not in (None, ""):
            state.order["ask"] = self._decimal_text(ask) or str(ask).strip()

    def _mt5_limit_price_error(self, state: WizardState, price_text: str) -> Optional[str]:
        try:
            price = Decimal(str(price_text))
        except Exception:
            return None
        side = str(state.order.get("side") or "").strip().lower()
        bid_raw = state.order.get("bid")
        ask_raw = state.order.get("ask")
        try:
            bid = Decimal(str(bid_raw)) if bid_raw not in (None, "") else Decimal("0")
        except Exception:
            bid = Decimal("0")
        try:
            ask = Decimal(str(ask_raw)) if ask_raw not in (None, "") else Decimal("0")
        except Exception:
            ask = Decimal("0")
        info = state.resolved_instrument or {}
        tick_raw = info.get("price_increment") or info.get("tick_size")
        if tick_raw not in (None, ""):
            try:
                tick = Decimal(str(tick_raw))
            except Exception:
                tick = Decimal("0")
            if tick > 0 and (price / tick) != (price / tick).to_integral_value(rounding=ROUND_DOWN):
                return (
                    f"Price {price_text} is not a valid tick size ({tick}). "
                    "Enter a revised limit price."
                )
        if side == "buy" and ask > 0 and price >= ask:
            return (
                f"BUY LIMIT price must be below ask ({_comma_format(ask)}). "
                "Enter a revised limit price; it will not be converted to a market order."
            )
        if side == "sell" and bid > 0 and price <= bid:
            return (
                f"SELL LIMIT price must be above bid ({_comma_format(bid)}). "
                "Enter a revised limit price; it will not be converted to a market order."
            )
        return None


    def _format_order_volume_line(self, state: WizardState) -> str:
        volume = _comma_format(state.order.get("volume") or "")
        if self._is_mt5(state):
            token = self._mt5_token_code(state)
            return f"Volume: {volume} {token}".rstrip()
        return f"Volume: {volume}"

    def _format_order_volume_confirm_lines(self, state: WizardState) -> list:
        lines = [self._format_order_volume_line(state)]
        if self._is_mt5(state):
            lots = self._mt5_preview_lots(state)
            if lots:
                lines.append(f"Lots: {lots}")
            lines.append("Type: LIMIT")
        return lines

    def _mt5_preview_lots(self, state: WizardState) -> Optional[str]:
        info = state.resolved_instrument or {}
        contract_raw = info.get("contract_size")
        volume_raw = state.order.get("volume")
        if contract_raw in (None, "", "0") or volume_raw in (None, ""):
            return None
        try:
            contract = Decimal(str(contract_raw))
            token_qty = Decimal(str(volume_raw))
            if contract <= 0 or token_qty <= 0:
                return None
            lots = token_qty / contract
            text = format(lots.normalize(), "f")
            if "." in text:
                text = text.rstrip("0").rstrip(".") or "0"
            return text
        except Exception:
            return None


    def _render_new_order_volume(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_volume"
        symbol = self._new_order_symbol_line(state)
        side = str(state.order.get("side") or "").strip().lower()
        side_label = "🔵 Buy" if side == "buy" else "🔴 Sell" if side == "sell" else side.title()
        otype = str(state.order.get("order_type") or "limit").strip().lower()
        type_line = f"Type: {'Market' if otype == 'market' else 'Limit'}\n" if otype else ""
        header = (
            "New Order\n\n"
            f"Exchange: {self._exchange_display(state.exchange)}\n"
            f"Account: {state.account}\n"
            f"Symbol: {symbol}\n"
            f"Side: {side_label}\n"
            f"{type_line}\n"
        )
        return Screen(
            text=header + "Enter Volume:",
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_volume",
        )

    def _render_new_order_price(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_price"
        symbol = self._new_order_symbol_line(state)
        side = str(state.order.get("side") or "").strip().lower()
        side_label = "🔵 Buy" if side == "buy" else "🔴 Sell" if side == "sell" else side.title()
        volume_line = self._format_order_volume_line(state)
        quote_lines = ""
        if self._is_mt5(state):
            self._refresh_mt5_quote(state)
            bits = []
            if state.order.get("bid") not in (None, ""):
                bits.append(f"Bid: {_comma_format(state.order.get('bid'))}")
            if state.order.get("ask") not in (None, ""):
                bits.append(f"Ask: {_comma_format(state.order.get('ask'))}")
            if bits:
                quote_lines = "\n".join(bits) + "\n"
        price_prompt = "Enter Limit Price:" if self._is_mt5(state) else "Enter Price:"
        return Screen(
            text=(
                "New Order\n\n"
                f"Exchange: {self._exchange_display(state.exchange)}\n"
                f"Account: {state.account}\n"
                f"Symbol: {symbol}\n"
                f"Side: {side_label}\n"
                f"{volume_line}\n"
                f"{quote_lines}\n"
                f"{price_prompt}"
            ),
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_price",
        )

    def _render_new_order_confirm(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        symbol = self._new_order_symbol_line(state)
        side = str(state.order.get("side") or "").strip().lower()
        side_label = "🔵 Buy" if side == "buy" else "🔴 Sell" if side == "sell" else side.title()
        price = _comma_format(state.order.get("price") or "")
        lines = [
            "⚠️ Confirm New Order",
            "",
            f"Exchange: {self._exchange_display(state.exchange)}",
            f"Account: {state.account}",
            "",
            f"Symbol: {symbol}",
            f"Side: {side_label}",
        ]
        lines.extend(self._format_order_volume_confirm_lines(state))
        lines.extend(self._mt5_live_quote_lines(state))
        otype = str(state.order.get("order_type") or "limit").strip().lower()
        lines.append(f"Type: {'Market' if otype == 'market' else 'Limit'}")
        if otype == "market":
            lines.append("Price: Market")
        else:
            lines.append(f"Price: {price}")
        from plugins.trade.confirmation import bind_preview
        ident = bind_preview(state.order, dict(_new_order_fields(state), dry_run=False), client=self._desk, new=True)
        state.state = "new_order_confirm"
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[
                [_button_row(BUTTON_CONFIRM_ORDER[0], f"confirm:{ident}")],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="new_order_confirm",
        )

    def _render_new_order_result(self, chat_key: Tuple[Any, ...], response: CanonicalResponse) -> Screen:
        state = self._state_for(chat_key)
        state.state = "new_order_result"
        symbol = str(state.order.get("symbol") or state.symbol or "").strip()
        side = str(state.order.get("side") or "").strip().lower()
        side_label = "🔵 Buy" if side == "buy" else "🔴 Sell" if side == "sell" else side.title()
        lines = ["New Order"]
        order = response.order if response.success and getattr(response, "order", None) is not None else None
        if order is not None:
            status = str(getattr(order, "status", "") or "").strip().lower()
            is_preview = status in {"dry_run", "preview", "built"}
            lines.extend([
                "",
                "🧪 Order Preview Built" if is_preview else "✅ Order Submitted",
                f"Exchange: {state.exchange}",
                f"Account: {state.account}",
                "",
                f"{side_label} {symbol}",
            ])
            if is_preview:
                lines.append("Live submission: No")
                lines.append("Signed/submitted: No")
            lines.append(f"Verified on exchange: {'Yes' if order.verified else 'No'}")
        else:
            error = response.error
            lines.extend(_render_error_lines(error, "Order submission failed."))
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="new_order_result",
        )

    def _render_new_order_text_error(self, chat_key: Tuple[Any, ...], field: str, message: str) -> Screen:
        state = self._state_for(chat_key)
        if field == "volume":
            label = "Enter Volume:"
        elif self._is_mt5(state):
            label = "Enter Limit Price:"
        else:
            label = "Enter Price:"
        return Screen(
            text=f"New Order\n\n{message}\n\n{label}",
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_volume" if field == "volume" else "awaiting_price",
        )

    def _render_new_order_type(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "new_order_type"
        symbol = self._new_order_symbol_line(state)
        side = str(state.order.get("side") or "").strip().lower()
        side_label = "🔵 Buy" if side == "buy" else "🔴 Sell" if side == "sell" else side.title()
        return Screen(
            text=(
                "New Order\n\n"
                f"Exchange: {self._exchange_display(state.exchange)}\n"
                f"Account: {state.account}\n"
                f"Symbol: {symbol}\n"
                f"Side: {side_label}\n\n"
                "Select Type:"
            ),
            buttons=[
                [_button_row(*BUTTON_ORDER_LIMIT), _button_row(*BUTTON_ORDER_MARKET)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="new_order_type",
        )

    def _handle_new_order_type(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            return self._render_new_order_side(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "otype:limit":
            state.order["order_type"] = "limit"
            return self._render_new_order_volume(chat_key)
        if suffix == "otype:market":
            state.order["order_type"] = "market"
            state.order.pop("price", None)
            return self._render_new_order_volume(chat_key)
        return self._render_new_order_type(chat_key)

    def _handle_new_order_side(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            return self._render_new_order(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "side:buy":
            state.order["side"] = "buy"
            if self._agent_supports_market_order(state.exchange):
                return self._render_new_order_type(chat_key)
            state.order["order_type"] = "limit"
            return self._render_new_order_volume(chat_key)
        if suffix == "side:sell":
            state.order["side"] = "sell"
            if self._agent_supports_market_order(state.exchange):
                return self._render_new_order_type(chat_key)
            state.order["order_type"] = "limit"
            return self._render_new_order_volume(chat_key)
        return self._render_new_order_side(chat_key)

    def _handle_new_order_text(self, chat_key: Tuple[Any, ...], text: str) -> Screen:
        state = self._state_for(chat_key)
        value = self._decimal_text(text)
        if value is None:
            field = "volume" if state.state == "awaiting_volume" else "price"
            return self._render_new_order_text_error(chat_key, field, "Please enter a positive numeric value.")
        if state.state == "awaiting_volume":
            state.order["volume"] = value
            if str(state.order.get("order_type") or "limit").strip().lower() == "market":
                return self._render_new_order_confirm(chat_key)
            return self._render_new_order_price(chat_key)
        if state.state == "awaiting_price":
            if self._is_mt5(state):
                limit_error = self._mt5_limit_price_error(state, value)
                if limit_error:
                    return self._render_new_order_text_error(chat_key, "price", limit_error)
            state.order["price"] = value
            return self._render_new_order_confirm(chat_key)
        return self._render_new_order(chat_key)

    def _handle_position_price_text(self, chat_key: Tuple[Any, ...], text: str) -> Screen:
        state = self._state_for(chat_key)
        raw = str(text or "").strip().replace(",", "")
        try:
            value = Decimal(raw)
        except Exception:  # noqa: BLE001
            return self._render_position_tp_input(chat_key) if state.state == "awaiting_tp_price" else self._render_position_sl_input(chat_key)
        if value < 0:
            return self._render_position_tp_input(chat_key) if state.state == "awaiting_tp_price" else self._render_position_sl_input(chat_key)
        rendered = format(value.normalize(), "f") if value != 0 else "0"
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".") or "0"
        if state.state == "awaiting_tp_price":
            state.position["tp_price_input"] = rendered
            return self._render_position_tp_confirm(chat_key, rendered)
        if state.state == "awaiting_sl_price":
            state.position["sl_price_input"] = rendered
            return self._render_position_sl_confirm(chat_key, rendered)
        return self._render_position_detail(chat_key, state.position)

    def _preview_button(self, holder, fields, prefix="confirm"):
        from plugins.trade.confirmation import bind_preview
        ident = bind_preview(holder, fields, client=self._desk, new=True)
        return f"{prefix}:{ident}"

    @staticmethod
    def _claim_button(holder, fields, suffix, prefix="confirm"):
        from plugins.trade.confirmation import claim_preview
        action, _, ident = suffix.partition(":")
        return claim_preview(holder, fields, ident if action == prefix else None, desk="perp")

    @staticmethod
    def _receipt_screen(state, ident, message):
        state.last_pending_id = ident
        return Screen(message, [[_button_row("Check status", f"receipt:{ident}")],
                                [_button_row(*BUTTON_BACK)]], state.state)

    def _pending_screen(self, state, response, request):
        from plugins.trade.confirmation import pending_receipt
        pending = pending_receipt(response, request["operation_id"])
        if pending:
            return self._receipt_screen(state, request["operation_id"], pending["message"])

    def _set_tp_fields(self, state):
        request = {
            "operation": "set_tp",
            "exchange": state.exchange or "",
            "account": state.account or "",
            "symbol": state.position.get("symbol") or "",
            "side": _request_side(state.position.get("side")),
            "price": state.position.get("tp_price_input") if state.position.get("tp_price_input") is not None else "",
            "dry_run": False,
        }
        ticket = state.position.get("ticket")
        if ticket not in (None, ""):
            request["ticket"] = ticket
        tickets = self._position_request_tickets(state)
        if tickets:
            request["tickets"] = tickets
        return request

    def _set_sl_fields(self, state):
        request = {
            "operation": "set_sl",
            "exchange": state.exchange or "",
            "account": state.account or "",
            "symbol": state.position.get("symbol") or "",
            "side": _request_side(state.position.get("side")),
            "price": state.position.get("sl_price_input") if state.position.get("sl_price_input") is not None else "",
            "dry_run": False,
        }
        ticket = state.position.get("ticket")
        if ticket not in (None, ""):
            request["ticket"] = ticket
        tickets = self._position_request_tickets(state)
        if tickets:
            request["tickets"] = tickets
        return request

    def _close_position_fields(self, state):
        request = {
            "operation": "close_position",
            "exchange": state.exchange or "",
            "account": state.account or "",
            "symbol": state.position.get("symbol") or "",
            "side": _request_side(state.position.get("side")),
            "dry_run": False,
        }
        ticket = state.position.get("ticket")
        if ticket not in (None, ""):
            request["ticket"] = ticket
        tickets = self._position_request_tickets(state)
        if tickets:
            request["tickets"] = tickets
        return request

    def _cancel_order_fields(self, state):
        request = {
            "operation": "cancel_order",
            "exchange": state.exchange or "",
            "account": state.account or "",
            "ticket": state.cancel.get("ticket"),
            "symbol": state.cancel.get("symbol") or "",
            "side": state.cancel.get("side") or "",
        }
        return request

    def _cancel_order_group_fields(self, state):
        request = {
            "operation": "cancel_order_group",
            "exchange": state.exchange or "",
            "account": state.account or "",
            "symbol": state.cancel.get("symbol") or "",
            "side": state.cancel.get("side") or "",
            "dry_run": False,
        }
        order_type = str(state.cancel.get("order_type") or "").strip()
        if order_type:
            request["order_type"] = order_type
        if state.cancel.get("classification"):
            request["classification"] = state.cancel["classification"]
        if "order_ids" in state.cancel:
            request["order_ids"] = list(state.cancel["order_ids"])
        tickets = list(state.cancel.get("tickets") or [])
        if tickets:
            request["tickets"] = tickets
        progress = state.cancel.get("on_progress")
        if callable(progress):
            request["on_progress"] = progress
        return request

    @staticmethod
    def _stale_preview(state):
        return Screen("Preview changed or already submitted. Nothing else was sent.",
                      [[_button_row(*BUTTON_BACK)]], state.state)

    def _handle_new_order_confirm(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            if str(state.order.get("order_type") or "limit").strip().lower() == "market":
                return self._render_new_order_volume(chat_key)
            return self._render_new_order_price(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        from plugins.trade.confirmation import claim_preview, pending_receipt
        request = claim_preview(state.order, dict(_new_order_fields(state), dry_run=False),
                                suffix.removeprefix("confirm:") if suffix.startswith("confirm:") else None, desk="perp")
        if request is None:
            return self._stale_preview(state)
        self._invalidate_list_screens(chat_key)
        response = self._desk.execute(request)
        pending = pending_receipt(response, request["operation_id"])
        if pending:
            state.state = "new_order_result"
            return self._receipt_screen(state, request["operation_id"], pending["message"])
        return self._render_new_order_result(chat_key, response)

    def _handle_awaiting_text(self, chat_key: Tuple[Any, ...], text: str) -> Screen:
        state = self._state_for(chat_key)
        if state.state in {
            "awaiting_ladder_order_count",
            "awaiting_ladder_total_volume",
            "awaiting_ladder_start_price",
            "awaiting_ladder_end_price",
        }:
            return self._handle_awaiting_ladder_text(chat_key, text)
        if state.state in {"awaiting_volume", "awaiting_price"}:
            return self._handle_new_order_text(chat_key, text)
        if state.state in {"awaiting_tp_price", "awaiting_sl_price"}:
            return self._handle_position_price_text(chat_key, text)
        if state.state == "summative_protection_price":
            return self._handle_summative_protection_price(chat_key, text)
        return self._render_new_order(chat_key)

    def _render_ladder(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "ladder"
        state.flow = "ladder"
        state.symbol = None
        state.requested_symbol = None
        state.resolved_instrument = None
        state.ladder.clear()
        return Screen(
            text=(
                "Ladder\n\n"
                "Select Distribution:"
            ),
            buttons=[
                [_button_row(*BUTTON_LADDER_HALF_GAUSSIAN)],
                [_button_row(*BUTTON_LADDER_UNIFORM)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="ladder",
        )

    def _handle_new_order_text_callback(self, chat_key: Tuple[Any, ...], suffix: str, field: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            if field == "volume":
                if self._agent_supports_market_order(state.exchange):
                    return self._render_new_order_type(chat_key)
                return self._render_new_order_side(chat_key)
            return self._render_new_order_volume(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_new_order_volume(chat_key) if field == "volume" else self._render_new_order_price(chat_key)

    def _handle_new_order_result(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_action(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_action(chat_key)

    def _handle_ladder(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            return self._render_action(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "distribution:half_gaussian":
            state.ladder["distribution"] = "half_gaussian"
            return self._render_ladder_symbol(chat_key)
        if suffix == "distribution:uniform":
            state.ladder["distribution"] = "uniform"
            return self._render_ladder_symbol(chat_key)
        return self._render_ladder(chat_key)

    def _render_ladder_symbol(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "ladder_symbol"
        state.flow = "ladder"
        state.symbol = None
        state.resolved_instrument = None
        return Screen(
            text=(
                "Ladder\n\n"
                "Select Symbol:"
            ),
            buttons=[
                [_button_row(*BUTTON_SYMBOL_BTC), _button_row(*BUTTON_SYMBOL_ETH)],
                [_button_row(*BUTTON_SYMBOL_HYPE), _button_row(*BUTTON_SYMBOL_SOL)],
                [_button_row(*BUTTON_OTHER_SYMBOL)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="ladder_symbol",
        )

    def _render_ladder_awaiting_symbol(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_symbol"
        state.flow = "ladder"
        state.symbol = None
        state.resolved_instrument = None
        return Screen(
            text=(
                "Ladder\n\n"
                "Enter Symbol:"
            ),
            buttons=[
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="awaiting_symbol",
        )

    def _handle_ladder_symbol(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            return self._render_ladder(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "other":
            return self._render_ladder_awaiting_symbol(chat_key)
        if suffix.startswith("symbol:"):
            symbol = suffix[len("symbol:"):].strip()
            if symbol.lower() == "other":
                return self._render_ladder_awaiting_symbol(chat_key)
            if not symbol:
                return self._render_ladder_symbol(chat_key)
            return self._apply_entered_instrument(chat_key, symbol)
        return self._render_ladder_symbol(chat_key)

    def _render_ladder_side(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "ladder_side"
        state.flow = "ladder"
        symbol = self._new_order_symbol_line(state) if self._is_mt5(state) else (state.symbol or "")
        quote = "\n".join(self._mt5_live_quote_lines(state))
        extra = f"{quote}\n" if quote else ""
        return Screen(
            text=(
                "Ladder\n\n"
                f"Symbol: {symbol}\n"
                f"{extra}"
                "Select Side:"
            ),
            buttons=[
                [_button_row(*BUTTON_LADDER_BUY), _button_row(*BUTTON_LADDER_SELL)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="ladder_side",
        )

    def _handle_ladder_side(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            return self._render_ladder_symbol(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "side:buy":
            state.ladder["side"] = "buy"
            return self._render_ladder_order_count(chat_key)
        if suffix == "side:sell":
            state.ladder["side"] = "sell"
            return self._render_ladder_order_count(chat_key)
        return self._render_ladder_side(chat_key)

    def _render_ladder_order_count(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_ladder_order_count"
        state.flow = "ladder"
        return Screen(
            text="Ladder\n\nEnter Number of Orders:",
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_ladder_order_count",
        )

    def _render_ladder_total_volume(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_ladder_total_volume"
        state.flow = "ladder"
        return Screen(
            text="Ladder\n\nEnter Total Volume:",
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_ladder_total_volume",
        )

    def _render_ladder_start_price(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_ladder_start_price"
        state.flow = "ladder"
        return Screen(
            text="Ladder\n\nEnter Start Price:",
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_ladder_start_price",
        )

    def _render_ladder_end_price(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_ladder_end_price"
        state.flow = "ladder"
        return Screen(
            text="Ladder\n\nEnter End Price:",
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_ladder_end_price",
        )

    def _render_ladder_confirm(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        ladder = state.ladder
        symbol = str(ladder.get("symbol") or state.symbol or "").strip()
        distribution = str(ladder.get("distribution") or "").strip()
        side = str(ladder.get("side") or "").strip().lower()
        side_label = "🔵 Buy" if side == "buy" else "🔴 Sell" if side == "sell" else side.title()
        requested_count = ladder.get("order_count", "")
        total_volume = ladder.get("total_volume", "")
        start_price = ladder.get("start_price", "")
        end_price = ladder.get("end_price", "")
        if self._is_mt5(state):
            symbol = self._new_order_symbol_line(state) or symbol
            lines = [
                "⚠️ Confirm Ladder",
                "",
                f"Exchange: {self._exchange_display(state.exchange)}",
                f"Account: {state.account}",
                f"Symbol: {symbol}",
                f"Side: {side_label}",
                "Type: LIMIT",
                f"Distribution: {'Half Gaussian' if distribution == 'half_gaussian' else 'Uniform' if distribution == 'uniform' else distribution}",
                f"Orders: {requested_count}",
            ]
            token = self._mt5_token_code(state)
            lines.append(f"Total volume: {_comma_format(total_volume)} {token}".rstrip())
            info = state.resolved_instrument or {}
            contract = info.get("contract_size") or ladder.get("contract_size")
            if contract not in (None, "") and total_volume not in (None, ""):
                try:
                    lots = Decimal(str(total_volume)) / Decimal(str(contract))
                    lot_txt = format(lots.normalize(), "f")
                    if "." in lot_txt:
                        lot_txt = lot_txt.rstrip("0").rstrip(".") or "0"
                    lines.append(f"Total lots: {lot_txt}")
                except Exception:
                    pass
            lines.extend(self._mt5_ladder_volume_lines(state, total_volume, requested_count, side))
            lines.extend(self._mt5_live_quote_lines(state))
            lines.extend(
                [
                    f"Start Price: {_comma_format(start_price)}",
                    f"End Price: {_comma_format(end_price)}",
                    f"Price range: {_comma_format(start_price)} – {_comma_format(end_price)}",
                    "",
                    "Smallest size near Start",
                    "Largest size near End",
                ]
            )
        else:
            lines = [
                "⚠️ Confirm Ladder",
                "",
                f"Exchange: {state.exchange}",
                f"Account: {state.account}",
                f"Symbol: {symbol}",
                f"Side: {side_label}",
                f"Distribution: {'Half Gaussian' if distribution == 'half_gaussian' else 'Uniform' if distribution == 'uniform' else distribution}",
                f"Orders: {requested_count}",
            ]
            lines.append(f"Total Volume: {_comma_format(total_volume)}")
            lines.extend(
                [
                    f"Start Price: {_comma_format(start_price)}",
                    f"End Price: {_comma_format(end_price)}",
                    "",
                    "Smallest size near Start",
                    "Largest size near End",
                ]
            )
        button = self._preview_button(state.ladder, self._ladder_request(state))
        state.state = "ladder_confirm"
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[
                [_button_row(BUTTON_LADDER_CONFIRM[0], button)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="ladder_confirm",
        )

    def _handle_awaiting_ladder_text(self, chat_key: Tuple[Any, ...], text: str) -> Screen:
        state = self._state_for(chat_key)
        value = (text or "").strip()
        if not value:
            return self._render_ladder_text_error(chat_key, state.state, "Please enter a value.")
        if state.state == "awaiting_ladder_order_count":
            try:
                count = int(value)
            except Exception:  # noqa: BLE001
                return self._render_ladder_text_error(chat_key, state.state, "Order count must be a whole number.")
            if count <= 0:
                return self._render_ladder_text_error(chat_key, state.state, "Order count must be greater than zero.")
            state.ladder["order_count"] = str(count)
            return self._render_ladder_total_volume(chat_key)
        if state.state == "awaiting_ladder_total_volume":
            state.ladder["total_volume"] = value
            return self._render_ladder_start_price(chat_key)
        if state.state == "awaiting_ladder_start_price":
            state.ladder["start_price"] = value
            return self._render_ladder_end_price(chat_key)
        if state.state == "awaiting_ladder_end_price":
            start = self._decimal_for_ladder(state.ladder.get("start_price"))
            end = self._decimal_for_ladder(value)
            if start is None or end is None:
                return self._render_ladder_text_error(chat_key, state.state, "Prices must be valid numbers.")
            side = str(state.ladder.get("side") or "").strip().lower()
            if side == "buy" and not (end < start):
                return self._render_ladder_text_error(chat_key, state.state, "For a BUY ladder, End Price must be lower than Start Price.")
            if side == "sell" and not (end > start):
                return self._render_ladder_text_error(chat_key, state.state, "For a SELL ladder, End Price must be higher than Start Price.")
            state.ladder["end_price"] = value
            return self._render_ladder_confirm(chat_key)
        return self._render_ladder(chat_key)

    def _render_ladder_text_error(self, chat_key: Tuple[Any, ...], state_name: str, message: str) -> Screen:
        state = self._state_for(chat_key)
        title = "Ladder"
        if state_name == "awaiting_ladder_order_count":
            buttons = [[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]]
            return Screen(text=f"{title}\n\nEnter Number of Orders:\n\n{message}", buttons=buttons, state=state_name)
        if state_name == "awaiting_ladder_total_volume":
            buttons = [[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]]
            return Screen(text=f"{title}\n\nEnter Total Volume:\n\n{message}", buttons=buttons, state=state_name)
        if state_name == "awaiting_ladder_start_price":
            buttons = [[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]]
            return Screen(text=f"{title}\n\nEnter Start Price:\n\n{message}", buttons=buttons, state=state_name)
        buttons = [[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]]
        return Screen(text=f"{title}\n\nEnter End Price:\n\n{message}", buttons=buttons, state=state_name)

    def _handle_ladder_text_callback(self, chat_key: Tuple[Any, ...], suffix: str, field: str) -> Screen:
        if suffix == "back":
            if field == "order_count":
                return self._render_ladder_side(chat_key)
            if field == "total_volume":
                return self._render_ladder_order_count(chat_key)
            if field == "start_price":
                return self._render_ladder_total_volume(chat_key)
            if field == "end_price":
                return self._render_ladder_start_price(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_ladder_text_for_field(chat_key, field)

    def _render_ladder_text_for_field(self, chat_key: Tuple[Any, ...], field: str) -> Screen:
        if field == "order_count":
            return self._render_ladder_order_count(chat_key)
        if field == "total_volume":
            return self._render_ladder_total_volume(chat_key)
        if field == "start_price":
            return self._render_ladder_start_price(chat_key)
        return self._render_ladder_end_price(chat_key)

    def _decimal_for_ladder(self, value: Any) -> Optional[Decimal]:
        try:
            text = str(value).strip()
            if not text:
                return None
            return Decimal(text)
        except Exception:  # noqa: BLE001
            return None

    def _ladder_request(self, state, resume=False):
        total_volume = state.ladder.get("total_volume") or (state.ladder.get("incomplete") or {}).get("requested_volume") or ""
        execution_id = str(state.ladder.get("execution_id") or (state.ladder.get("incomplete") or {}).get("execution_id") or "").strip()
        if not execution_id:
            import uuid as _uuid
            execution_id = _uuid.uuid4().hex
            state.ladder["execution_id"] = execution_id
        request = {
            "operation": "ladder",
            "exchange": state.exchange or "",
            "account": state.account or "",
            "symbol": state.ladder.get("symbol") or state.symbol or "",
            "side": state.ladder.get("side") or "",
            "distribution": state.ladder.get("distribution") or "",
            "order_count": state.ladder.get("order_count") or "",
            "total_volume": total_volume,
            "start_price": state.ladder.get("start_price") or "",
            "end_price": state.ladder.get("end_price") or "",
            "execution_id": execution_id,
            "dry_run": False,
        }
        if resume:
            request["resume"] = True
            incomplete = state.ladder.get("incomplete") if isinstance(state.ladder.get("incomplete"), dict) else {}
            if incomplete.get("child_states"):
                request["child_states"] = incomplete.get("child_states")
            for key in ("symbol", "side", "distribution", "order_count", "total_volume", "start_price", "end_price"):
                if not request.get(key):
                    request[key] = incomplete.get(key) or state.ladder.get(key) or ""
        if callable(state.ladder.get("on_progress")):
            request["on_progress"] = state.ladder.get("on_progress")
        if state.ladder.get("volume_step_lots"):
            request["size_increment"] = state.ladder.get("volume_step_lots")
        if state.ladder.get("total_volume_underlying"):
            request["total_volume_underlying"] = state.ladder.get("total_volume_underlying")
            request["volume_unit"] = state.ladder.get("qty_unit") or ""
            request["contract_size"] = state.ladder.get("contract_size") or ""
        return request

    def _handle_ladder_confirm(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_ladder_end_price(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        resume = suffix.startswith("resume_confirm:")
        state = self._state_for(chat_key)
        if resume:
            incomplete = state.ladder.get("incomplete") if isinstance(state.ladder.get("incomplete"), dict) else state.ladder
            unknown = int((incomplete or {}).get("unknown_order_count") or 0)
            if unknown > 0:
                return Screen(
                    text="Cannot resume: one or more children remain uncertain. Reconcile them before submitting anything else.",
                    buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
                    state="ladder_result",
                )
            if str((incomplete or {}).get("failed_stage") or "") == "gas":
                return Screen(
                    text="Cannot resume: the last batch was rejected before execution because the Hermes signer address balance cannot cover gas. Check signer funding, then start a new ladder. Do not treat the last successful digest as failed.",
                    buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
                    state="ladder_result",
                )
        request = self._claim_button(state.ladder, self._ladder_request(state, resume), suffix,
                                     "resume_confirm" if resume else "confirm")
        if request is None:
            return self._stale_preview(state)
        if state.exchange in {"pacifica", "lighter", "aftermath"}:
            # Mark before calling the blocking desk: concurrent Confirm
            # callbacks see the in-flight state instead of submitting twice.
            state.state = "ladder_submitting"
        try:
            response: CanonicalResponse = self._desk.execute(request)
        except Exception:
            if state.exchange in {"pacifica", "lighter", "aftermath"}:
                state.state = "ladder_result"
            raise
        execution_id = request["execution_id"]
        state.state = "ladder_result"
        pending = self._pending_screen(state, response, request)
        if pending:
            return pending
        lines = ["Ladder"]
        data = response.data if isinstance(response.data, dict) else {}
        requested = data.get("requested")
        succeeded = data.get("succeeded")
        failed = data.get("failed")
        if requested is None and getattr(response, "ladder", None) is not None:
            requested = response.ladder.requested_order_count
        if succeeded is None and getattr(response, "ladder", None) is not None:
            succeeded = response.ladder.submitted_order_count
            if failed is None and response.ladder.requested_order_count is not None:
                failed = max(0, int(response.ladder.requested_order_count) - int(response.ladder.submitted_order_count or 0))
        ladder_obj = getattr(response, "ladder", None)
        if response.exchange == "azverse" and ladder_obj is not None:
            lines.extend(
                [
                    "",
                    f"Status: {ladder_obj.status}",
                    f"Requested orders: {ladder_obj.requested_order_count}",
                    f"Accepted orders: {data.get('accepted', ladder_obj.accepted_child_count or 0)}",
                    f"Rejected orders: {data.get('rejected', ladder_obj.rejected_child_count or 0)}",
                    f"Unknown orders: {data.get('unknown', ladder_obj.uncertain_child_count or 0)}",
                    f"Unsubmitted orders: {data.get('unsubmitted', ladder_obj.not_attempted_child_count or 0)}",
                    f"Accepted volume: {data.get('accepted_volume', ladder_obj.submitted_volume)}",
                ]
            )
            if not response.success:
                lines.extend(_render_error_lines(response.error, "Ladder submission failed."))
        elif response.exchange == "pacifica" and ladder_obj is not None:
            lines.extend([
                "",
                f"Status: {ladder_obj.status}",
                f"Requested: {ladder_obj.requested_order_count}",
                f"Accepted: {ladder_obj.accepted_child_count or 0}",
                f"Rejected: {ladder_obj.rejected_child_count or 0}",
                f"Uncertain: {ladder_obj.uncertain_child_count or 0}",
                f"Not attempted: {ladder_obj.not_attempted_child_count or 0}",
            ])
            if not ladder_obj.verified or ladder_obj.uncertain_child_count:
                lines.append("Note: Some orders were not verified or remain uncertain; check history before any retry.")
            if ladder_obj.exchange_reason:
                lines.append(f"Exchange errors: {ladder_obj.exchange_reason}")
        elif response.exchange == "aftermath" and ladder_obj is not None and _aftermath_ladder_fully_complete(data, ladder_obj):
            requested_volume = data.get("requested_volume") or ladder_obj.requested_volume
            confirmed_volume = data.get("confirmed_volume") or data.get("quantization", {}).get("quantized_total_volume") or ladder_obj.submitted_volume
            if isinstance(data.get("quantization"), dict) and data["quantization"].get("quantized_total_volume"):
                confirmed_volume = data.get("confirmed_volume") or data["quantization"]["quantized_total_volume"]
            lines.extend([
                "",
                "☑ Ladder Successfully Placed",
                f"Requested: {data.get('requested_order_count', ladder_obj.requested_order_count)} orders / {requested_volume}",
                f"Confirmed: {data.get('confirmed_order_count', ladder_obj.accepted_child_count or 0)} orders / {confirmed_volume}",
                f"Unknown: {data.get('unknown_order_count', 0)}",
                f"Failed: {data.get('failed_order_count', 0)}",
                f"Unsubmitted: {data.get('unsubmitted_order_count', 0)}",
            ])
            if data.get("last_successful_digest") or data.get("transaction_digest"):
                lines.append(f"Last successful digest: {data.get('last_successful_digest') or data.get('transaction_digest')}")
            if data.get("ladder_id") or data.get("execution_id"):
                lines.append(f"Ladder ID: {data.get('ladder_id') or data.get('execution_id')}")
        elif response.exchange == "aftermath" and ladder_obj is not None and getattr(ladder_obj, "partial", False):
            lines.extend([
                "",
                "⚠️ Ladder Partially Placed",
                f"Requested: {requested} orders / {data.get('requested_volume') or ladder_obj.requested_volume}",
                f"Confirmed placed: {data.get('confirmed_order_count', ladder_obj.accepted_child_count or 0)} orders / {data.get('confirmed_volume', ladder_obj.submitted_volume)}",
                f"Unsubmitted: {data.get('unsubmitted_order_count', ladder_obj.not_attempted_child_count or 0)} orders / {data.get('unsubmitted_volume', '0')}",
                f"Unknown: {data.get('unknown_order_count', ladder_obj.uncertain_child_count or 0)} orders / {data.get('unknown_volume', '0')}",
                f"Failed: {data.get('failed_order_count', ladder_obj.rejected_child_count or 0)} orders / {data.get('failed_volume', '0')}",
                f"Failed stage: {data.get('failed_stage') or 'verify'}",
            ])
            if data.get("last_successful_digest") or data.get("transaction_digest"):
                lines.append(f"Last successful digest: {data.get('last_successful_digest') or data.get('transaction_digest')}")
            if data.get("failed_transaction_digest"):
                lines.append(f"Failed digest: {data.get('failed_transaction_digest')}")
            elif str(data.get("failed_stage") or "") == "gas":
                lines.append("Failed digest: none (pre-execution gas rejection)")
            if data.get("failure_code"):
                lines.append(f"Code: {data.get('failure_code')}")
            if data.get("ladder_id"):
                lines.append(f"Ladder ID: {data.get('ladder_id')}")
            if data.get("first_error"):
                lines.append(f"Detail: {data.get('first_error')}")
            failures = data.get("failures") if isinstance(data, dict) else None
            if isinstance(failures, list) and failures:
                shown = failures[:5]
                lines.append(f"Failures ({len(failures)}):")
                for item in shown:
                    if isinstance(item, dict):
                        code = item.get("error") or item.get("code") or item.get("retcode") or "failed"
                        lines.append(f"- {code}")
                    else:
                        lines.append(f"- {item}")
        elif response.exchange == "aftermath" and isinstance(data, dict) and not response.success:
            headline = (
                "⚠️ Ladder Verification Timed Out" if data.get("failure_code") == "LADDER_VERIFICATION_TIMEOUT"
                else ("⚠️ Ladder Build Failed" if data.get("failed_stage") == "build"
                else ("⚠️ Ladder Gas Rejected" if data.get("failed_stage") == "gas"
                else "⚠️ Ladder Submission Failed"))
            )
            lines.extend([
                "",
                headline,
                f"Requested: {requested} orders / {data.get('requested_volume') or (ladder_obj.requested_volume if ladder_obj else '')}",
                f"Confirmed placed: {data.get('confirmed_order_count', ladder_obj.accepted_child_count or 0)} orders / {data.get('confirmed_volume', ladder_obj.submitted_volume if ladder_obj is not None else '0')}",
                f"Submitted but unverified: {data.get('unknown_order_count', ladder_obj.uncertain_child_count or 0)} orders / {data.get('unknown_volume', '0')}",
                f"Definitively failed: {data.get('failed_order_count', ladder_obj.rejected_child_count or 0)} orders / {data.get('failed_volume', '0')}",
                f"Unsubmitted: {data.get('unsubmitted_order_count', ladder_obj.not_attempted_child_count or 0)} orders / {data.get('unsubmitted_volume', '0')}",
                f"Failed stage: {data.get('failed_stage') or 'verify'}",
            ])
            if data.get("verify_attempts") is not None:
                lines.append(f"Verification attempts: {data.get('verify_attempts')}")
            failed_batches = [
                item for item in (data.get("batches") or [])
                if isinstance(item, dict) and item.get("status") in {"failed", "partial"}
            ]
            if failed_batches:
                first_failed = failed_batches[0]
                lines.append(f"Failed batch: {first_failed.get('batch')}")
            if data.get("last_successful_digest") or data.get("transaction_digest"):
                lines.append(f"Last successful digest: {data.get('last_successful_digest') or data.get('transaction_digest')}")
            if data.get("failed_transaction_digest"):
                lines.append(f"Failed digest: {data.get('failed_transaction_digest')}")
            elif str(data.get("failed_stage") or "") == "gas":
                lines.append("Failed digest: none (pre-execution gas rejection)")
            if data.get("failure_code"):
                lines.append(f"Code: {data.get('failure_code')}")
            if data.get("first_error"):
                lines.append(f"Detail: {data.get('first_error')}")
            failures = data.get("failures") if isinstance(data, dict) else None
            if isinstance(failures, list) and failures:
                shown = failures[:5]
                lines.append(f"Failures ({len(failures)}):")
                for item in shown:
                    if isinstance(item, dict):
                        code = item.get("error") or item.get("code") or item.get("retcode") or "failed"
                        lines.append(f"- {code}")
                    else:
                        lines.append(f"- {item}")
        elif response.success and (response.ladder is not None or requested is not None or succeeded is not None):
            lines.extend(["", "Submitted."])
            if requested is not None:
                lines.append(f"Requested: {requested}")
            if succeeded is not None:
                lines.append(f"Succeeded: {succeeded}")
            if failed is not None:
                lines.append(f"Failed: {failed}")
            ladder_obj = getattr(response, "ladder", None)
            if ladder_obj is not None and getattr(ladder_obj, "status", None):
                lines.append(f"Status: {ladder_obj.status}")
            plan = data.get("batch_plan") if isinstance(data, dict) else None
            if isinstance(plan, list) and plan:
                sizes = [str(item.get("size")) for item in plan if isinstance(item, dict) and item.get("size") is not None]
                if sizes:
                    lines.append(f"Batch plan: {'+'.join(sizes)} (size {data.get('batch_size', 50)})")
            batches = data.get("batches") if isinstance(data, dict) else None
            if isinstance(batches, list) and batches and isinstance(plan, list) and plan:
                ok_n = sum(1 for item in batches if isinstance(item, dict) and item.get("ok"))
                lines.append(f"Batches completed: {ok_n}/{len(plan)}")
            if (isinstance(data, dict) and data.get("rate_limited")) or (
                ladder_obj is not None and getattr(ladder_obj, "rate_limited", None)
            ):
                lines.append("Note: Bulk rate-limited later batches; resting children were kept.")
            reason = None
            if ladder_obj is not None:
                reason = getattr(ladder_obj, "exchange_reason", None)
            if not reason and isinstance(data, dict):
                reason = data.get("verification_error")
            if reason:
                lines.append(f"Detail: {reason}")
            failures = data.get("failures") if isinstance(data, dict) else None
            if isinstance(failures, list) and failures:
                shown = failures[:5]
                lines.append(f"Failures ({len(failures)}):")
                for item in shown:
                    if isinstance(item, dict):
                        code = item.get("error") or item.get("code") or item.get("retcode") or "failed"
                        lines.append(f"- {code}")
                    else:
                        lines.append(f"- {item}")
            if response.ladder is not None and not (requested is not None or succeeded is not None):
                ladder = response.ladder
                lines.extend(
                    [
                        f"Status: {ladder.status}",
                        f"Requested orders: {ladder.requested_order_count}",
                        f"Submitted orders: {ladder.submitted_order_count}",
                    ]
                )
        else:
            error = response.error
            lines.extend(_render_error_lines(error, "Ladder submission failed."))
        if response.exchange == "aftermath":
            if _aftermath_ladder_fully_complete(data, ladder_obj):
                state.ladder.pop("incomplete", None)
            else:
                incomplete = dict(data) if isinstance(data, dict) else {}
                if ladder_obj is not None:
                    incomplete.setdefault("requested_order_count", ladder_obj.requested_order_count)
                    incomplete.setdefault("confirmed_order_count", ladder_obj.accepted_child_count)
                    incomplete.setdefault("unknown_order_count", ladder_obj.uncertain_child_count)
                    incomplete.setdefault("failed_order_count", ladder_obj.rejected_child_count)
                    incomplete.setdefault("unsubmitted_order_count", ladder_obj.not_attempted_child_count)
                    incomplete.setdefault("requested_volume", ladder_obj.requested_volume)
                    incomplete.setdefault("confirmed_volume", ladder_obj.submitted_volume)
                incomplete["symbol"] = state.ladder.get("symbol") or incomplete.get("symbol")
                incomplete["side"] = state.ladder.get("side") or incomplete.get("side")
                incomplete["distribution"] = state.ladder.get("distribution") or incomplete.get("distribution")
                incomplete["order_count"] = state.ladder.get("order_count") or incomplete.get("requested_order_count")
                incomplete["total_volume"] = state.ladder.get("total_volume") or incomplete.get("requested_volume")
                incomplete["start_price"] = state.ladder.get("start_price")
                incomplete["end_price"] = state.ladder.get("end_price")
                incomplete["execution_id"] = execution_id
                state.ladder["execution_id"] = execution_id
                state.ladder["incomplete"] = incomplete
        buttons = [[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]]
        if response.exchange == "aftermath":
            incomplete = state.ladder.get("incomplete") if isinstance(state.ladder.get("incomplete"), dict) else {}
            unknown = int(incomplete.get("unknown_order_count") or 0)
            unsubmitted = int(incomplete.get("unsubmitted_order_count") or 0)
            if incomplete and not _aftermath_ladder_fully_complete(incomplete, ladder_obj):
                buttons.append([_button_row(*BUTTON_LADDER_INSPECT)])
                if unknown == 0 and unsubmitted > 0 and str(incomplete.get("failed_stage") or "") != "gas":
                    buttons.append([_button_row(*BUTTON_LADDER_RESUME)])
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=buttons,
            state="ladder_result",
        )

    def _handle_ladder_result(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        """Back from ladder result goes to the account action menu (not full restart)."""
        if suffix == "inspect":
            return self._render_aftermath_incomplete_ladder(chat_key)
        if suffix == "resume":
            return self._render_aftermath_resume_confirm(chat_key)
        if suffix.startswith("resume_confirm:"):
            return self._handle_ladder_confirm(chat_key, suffix)
        if suffix == "back":
            state = self._state_for(chat_key)
            incomplete = state.ladder.get("incomplete") if isinstance(state.ladder.get("incomplete"), dict) else None
            execution_id = state.ladder.get("execution_id")
            state.ladder.clear()
            state.flow = None
            if incomplete and not _aftermath_ladder_fully_complete(incomplete):
                state.ladder["incomplete"] = incomplete
                if execution_id:
                    state.ladder["execution_id"] = execution_id
            return self._render_action(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_action(chat_key)

    def _render_aftermath_incomplete_ladder(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "ladder_inspect"
        data = state.ladder.get("incomplete") if isinstance(state.ladder.get("incomplete"), dict) else {}
        unknown = int(data.get("unknown_order_count") or 0)
        unsubmitted = int(data.get("unsubmitted_order_count") or 0)
        title = "☑ Ladder Successfully Placed" if _aftermath_ladder_fully_complete(data) else "Aftermath incomplete ladder"
        lines = [
            title,
            "",
            f"Ladder ID: {data.get('ladder_id') or data.get('execution_id') or state.ladder.get('execution_id') or '—'}",
            f"Symbol: {data.get('symbol') or state.symbol or '—'}",
            f"Side: {data.get('side') or '—'}",
            f"Distribution: {data.get('distribution') or '—'}",
        ] + _aftermath_volume_breakdown_lines(data)
        if unknown:
            lines.append("")
            lines.append("Unknown children will not be submitted. Resume is blocked until they are reconciled.")
        buttons = [[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]]
        eligible_resume = int(data.get("failed_order_count") or 0) + unsubmitted
        if unknown == 0 and eligible_resume > 0 and not _aftermath_ladder_fully_complete(data):
            buttons.append([_button_row(*BUTTON_LADDER_RESUME)])
        return Screen(text="\n".join(lines), buttons=buttons, state="ladder_inspect")

    def _handle_aftermath_incomplete_ladder(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_action(chat_key)
        if suffix == "resume":
            return self._render_aftermath_resume_confirm(chat_key)
        if suffix.startswith("resume_confirm:"):
            return self._handle_ladder_confirm(chat_key, suffix)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_aftermath_incomplete_ladder(chat_key)

    def _render_aftermath_resume_confirm(self, chat_key: Tuple[Any, ...]) -> Screen:
        """Explicit confirmation before any resume submission."""
        state = self._state_for(chat_key)
        if state.state == "ladder_submitting":
            return Screen(
                text="A ladder is already executing. Wait for it to finish before resuming.",
                buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
                state="ladder_result",
            )
        data = state.ladder.get("incomplete") if isinstance(state.ladder.get("incomplete"), dict) else {}
        eligible = int(data.get("failed_order_count") or 0) + int(data.get("unsubmitted_order_count") or 0)
        lines = [
            "Confirm resume of Aftermath ladder",
            "",
            f"Children to place: {eligible} (definitively failed before submission + unsubmitted).",
            "Confirmed children will NOT be resubmitted. Original prices, sizes and client IDs are preserved.",
            "Fresh order-slot and gas checks run before anything is submitted.",
            "",
        ] + _aftermath_volume_breakdown_lines(data)
        state.state = "ladder_resume_confirm"
        return Screen(
            text="\n".join(lines),
            buttons=[[_button_row(BUTTON_LADDER_RESUME_CONFIRM[0], self._preview_button(state.ladder, self._ladder_request(state, True), "resume_confirm"))], [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="ladder_resume_confirm",
        )

    def _render_cancel_orders(self, chat_key: Tuple[Any, ...], refresh: bool) -> Screen:
        state = self._state_for(chat_key)
        if not refresh:
            cached = self._cached_list_screen(chat_key, "cancel_orders")
            if cached is not None:
                logger.info("trade wizard cache hit screen=cancel_orders")
                return cached
        state.state = "cancel_orders"
        state.flow = "cancel_orders"
        pending_keep = list(state.cancel.get("_pending") or [])
        state.cancel.clear()
        if pending_keep and not refresh:
            state.cancel["_pending"] = pending_keep
        exchange = state.exchange or ""
        account = state.account or ""
        request = {
            "operation": "positions_orders",
            "exchange": exchange,
            "account": account,
        }
        t0 = time.perf_counter()
        response: CanonicalResponse = self._desk.execute(request)
        logger.info(
            "trade wizard fetch screen=cancel_orders account=%s elapsed_ms=%.0f success=%s",
            account,
            (time.perf_counter() - t0) * 1000,
            bool(response.success),
        )
        header = f"❌ Cancel Orders -- {exchange} / {account}"
        lines: List[str] = [header, "", "Select orders to cancel:", ""]
        buttons: List[List[Dict[str, str]]] = []
        if response.success:
            order_groups = response.order_groups or []
            data = response.data if isinstance(getattr(response, "data", None), dict) else {}
            pending = (data or {}).get("pending_orders")
            state.cancel["_pending"] = list(pending) if isinstance(pending, list) else []
            lines.append(f"Open orders: {response.open_order_count or 0}")
            if order_groups:
                lines.append("")
                for group in order_groups:
                    lines.append(_order_group_summary_line(group))
                    lines.append("")
                    buttons.append([
                        _button_row(
                            _order_group_button_text(group),
                            (
                                f"cancel_group:{quote(str(group.symbol), safe='')}:{group.side}"
                                + (
                                    f":{quote(str(group.display_type), safe='')}"
                                    if str(getattr(group, "display_type", "") or "").strip()
                                    else ""
                                )
                            ),
                        )
                    ])
                if lines and not lines[-1]:
                    lines.pop()
            else:
                lines.append("No open orders.")
        else:
            err_code = response.error.code if response.error else "POSITIONS_ORDERS_UNAVAILABLE"
            err_msg = response.error.message if response.error else "Open orders unavailable."
            reason_line = None
            if response.error is not None and isinstance(getattr(response.error, "exchange_reason", None), str):
                reason_text = getattr(response.error, "exchange_reason", None)
                if reason_text and str(reason_text).strip():
                    reason_line = f"Reason: {reason_text}"
            extra_lines = [f"Error: {err_msg}"]
            if reason_line is not None:
                extra_lines.append(reason_line)
            extra_lines.append(f"({err_code})")
            lines.extend(extra_lines)
        if refresh:
            state.cancel.pop("refreshed", None)
        buttons.append([_button_row(*BUTTON_REFRESH)])
        buttons.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        screen = Screen(
            text="\n".join(lines).rstrip(),
            buttons=buttons,
            state="cancel_orders",
        )
        return self._store_list_screen(
            chat_key,
            "cancel_orders",
            screen,
            pending=list(state.cancel.get("_pending") or []),
        )

    def _cancel_group_details(self, chat_key: Tuple[Any, ...]) -> Optional[Any]:
        state = self._state_for(chat_key)
        exchange = state.exchange or ""
        account = state.account or ""
        symbol = str(state.cancel.get("symbol") or "").strip()
        side = str(state.cancel.get("side") or "").strip().lower()
        order_type = str(state.cancel.get("order_type") or "").strip()
        if not exchange or not account or not symbol or side not in {"buy", "sell"}:
            return None
        response = self._desk.execute(
            {
                "operation": "positions_orders",
                "exchange": exchange,
                "account": account,
            }
        )
        if not getattr(response, "success", False):
            return None
        for group in response.order_groups or []:
            if str(getattr(group, "symbol", "")).strip() != symbol:
                continue
            if str(getattr(group, "side", "")).strip().lower() != side:
                continue
            if order_type:
                display_type = str(getattr(group, "display_type", "") or "").strip()
                if display_type and display_type != order_type:
                    continue
            return group
        return None

    def _render_cancel_confirm(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        group = self._cancel_group_details(chat_key)
        symbol = str(state.cancel.get("symbol") or "").strip()
        side = str(state.cancel.get("side") or "").strip().lower()
        side_label = "Buy" if side == "buy" else "Sell" if side == "sell" else side.title()
        lines = [
            "⚠️ Confirm Cancellation",
            "",
            f"Exchange: {state.exchange}",
            f"Account: {state.account}",
            "",
            f"{_direction_emoji(side)} {symbol} {side}",
        ]
        state.cancel.pop("order_ids", None)
        if group is not None:
            if getattr(group, "classification", None):
                state.cancel["classification"] = group.classification
            if getattr(group, "order_ids", None) is not None:
                state.cancel["order_ids"] = list(group.order_ids)
            state.cancel["order_count"] = int(getattr(group, "order_count", 0) or 0)
            lines.extend([
                "",
                f"Orders: {getattr(group, 'order_count', 0)}",
                f"Total size: {_display_or_dash(getattr(group, 'total_size', ''))}",
                f"VWAP: {_rounded_money_display(getattr(group, 'vwap', ''))}",
            ])
            min_price = _display_or_dash(getattr(group, 'min_price', ''))
            max_price = _display_or_dash(getattr(group, 'max_price', ''))
            if min_price == max_price:
                lines.append(f"Range: @ {min_price}")
            else:
                lines.append(f"Range: {min_price}-{max_price}")
        from .venue_scope import scope_error
        fields = self._cancel_order_group_fields(state)
        error = scope_error(fields, "perp")
        if group is None or error:
            state.state = "cancel_orders"
            message = error["message"] if error else "Order group no longer available. Refresh before cancelling."
            return Screen(message, [[_button_row("Refresh", "refresh"), _button_row(*BUTTON_BACK)]], state.state)
        lines.extend([
            "Only the selected order IDs." if "order_ids" in fields else
            "Scope: entire matching group at execution, including newly opened orders.",
            "",
            f"Cancel this {symbol} {side_label} group?",
        ])
        state.state = "cancel_group_confirm"
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[
                [_button_row("✅ Confirm Cancel", self._preview_button(state.cancel, self._cancel_order_group_fields(state)))],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="cancel_group_confirm",
        )

    def _handle_cancel_orders(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "refresh":
            return self._render_cancel_orders(chat_key, refresh=True)
        if suffix == "back":
            state.account = None
            return self._render_select_account(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix.startswith("cancel_group:"):
            parts = suffix.split(":", 3)
            if len(parts) < 3:
                return self._render_cancel_orders(chat_key, refresh=False)
            _prefix, symbol, side = parts[0], parts[1], parts[2]
            order_type = parts[3] if len(parts) == 4 else ""
            pending = list(state.cancel.get("_pending") or [])
            state.cancel = {
                "symbol": unquote(symbol),
                "side": side,
                "order_type": unquote(order_type) if order_type else "",
                "_pending": pending,
            }
            if self._is_mt5(state):
                legs = self._mt5_pending_legs(state)
                state.cancel["tickets"] = [leg.get("ticket") for leg in legs if leg.get("ticket") not in (None, "")]
                total = Decimal("0")
                for leg in legs:
                    try:
                        total += Decimal(str(leg.get("volume") or leg.get("size") or "0"))
                    except Exception:
                        pass
                state.cancel["total_volume"] = format(total, "f").rstrip("0").rstrip(".") or "0"
                return self._render_mt5_group_confirm(chat_key)
            return self._render_cancel_confirm(chat_key)
        return self._render_cancel_orders(chat_key, refresh=False)

    def _mt5_pending_legs(self, state: WizardState) -> List[Dict[str, Any]]:
        symbol = str(state.cancel.get("symbol") or "").strip()
        side = str(state.cancel.get("side") or "").strip().lower()
        legs: List[Dict[str, Any]] = []
        for row in state.cancel.get("_pending") or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("symbol") or "").strip() != symbol:
                continue
            if str(row.get("side") or "").strip().lower() != side:
                continue
            legs.append(dict(row))
        return legs

    def _render_mt5_group_confirm(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "cancel_group_confirm"
        symbol = str(state.cancel.get("symbol") or "").strip()
        side = str(state.cancel.get("side") or "").strip().lower()
        tickets = [str(t) for t in (state.cancel.get("tickets") or []) if t not in (None, "")]
        ticket_line = ", ".join(f"#{t}" for t in tickets) if tickets else "—"
        lines = [
            "⚠️ Confirm Cancellation",
            "",
            f"Exchange: {self._exchange_display(state.exchange)}",
            f"Account: {state.account}",
            "",
            f"{_direction_emoji(side)} {symbol} {side}",
            f"Orders: {len(tickets)}",
            f"Total volume: {_display_or_dash(state.cancel.get('total_volume'))}",
            f"Tickets: {ticket_line}",
            "",
            "Cancel ALL pending tickets in this group?",
        ]
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[
                [_button_row("✅ Confirm Cancel", self._preview_button(state.cancel, self._cancel_order_group_fields(state)))],
                [_button_row("Cancel one ticket…", "tickets")],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="cancel_group_confirm",
        )

    def _render_mt5_cancel_group(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "cancel_group"
        symbol = str(state.cancel.get("symbol") or "").strip()
        side = str(state.cancel.get("side") or "").strip().lower()
        legs = self._mt5_pending_legs(state)
        if len(legs) == 1:
            state.cancel["ticket"] = legs[0].get("ticket")
            state.cancel["volume"] = legs[0].get("volume") or legs[0].get("size")
            state.cancel["price"] = legs[0].get("price") or legs[0].get("entry_price")
            return self._render_mt5_cancel_ticket_confirm(chat_key)
        lines = [
            f"❌ Cancel Orders — {self._exchange_display(state.exchange)} / {state.account}",
            "",
            f"{_direction_emoji(side)} {symbol} {side}",
            f"Orders: {len(legs)}",
            "",
            "Select a ticket to cancel:",
        ]
        buttons: List[List[Dict[str, str]]] = []
        for leg in legs:
            ticket = leg.get("ticket")
            size = str(leg.get("size") or leg.get("volume") or "").strip()
            price = str(leg.get("entry_price") or leg.get("price") or "").strip()
            buttons.append([_button_row(f"#{ticket} {size} @ {price}".strip(), f"cancel_ticket:{ticket}")])
        buttons.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        return Screen(text="\n".join(lines).rstrip(), buttons=buttons, state="cancel_group")

    def _handle_mt5_cancel_group(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            if state.cancel.get("tickets"):
                return self._render_mt5_group_confirm(chat_key)
            return self._render_cancel_orders(chat_key, refresh=False)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix.startswith("cancel_ticket:"):
            raw = suffix.split(":", 1)[1]
            ticket: Any = int(raw) if raw.isdigit() else raw
            leg = next(
                (item for item in self._mt5_pending_legs(state) if str(item.get("ticket")) == str(ticket)),
                {"ticket": ticket},
            )
            state.cancel["ticket"] = ticket
            state.cancel["volume"] = leg.get("volume") or leg.get("size")
            state.cancel["price"] = leg.get("price") or leg.get("entry_price")
            return self._render_mt5_cancel_ticket_confirm(chat_key)
        return self._render_mt5_cancel_group(chat_key)

    def _render_mt5_cancel_ticket_confirm(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "cancel_ticket_confirm"
        symbol = str(state.cancel.get("symbol") or "").strip()
        side = str(state.cancel.get("side") or "").strip().lower()
        ticket = state.cancel.get("ticket")
        lines = [
            "⚠️ Confirm Cancellation",
            "",
            f"Exchange: {self._exchange_display(state.exchange)}",
            f"Account: {state.account}",
            "",
            f"{_direction_emoji(side)} {symbol} {side}",
            f"Ticket: #{ticket}",
            f"Volume: {_display_or_dash(state.cancel.get('volume'))}",
            f"Price: {_display_or_dash(state.cancel.get('price'))}",
            "",
            "Cancel this ticket only?",
        ]
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[
                [_button_row("✅ Confirm Cancel", self._preview_button(state.cancel, self._cancel_order_fields(state)))],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="cancel_ticket_confirm",
        )

    def _handle_mt5_cancel_ticket_confirm(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            if len(self._mt5_pending_legs(state)) > 1:
                return self._render_mt5_cancel_group(chat_key)
            return self._render_cancel_orders(chat_key, refresh=False)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        state = self._state_for(chat_key)
        request = self._claim_button(state.cancel, self._cancel_order_fields(state), suffix)
        if request is None:
            return self._stale_preview(state)
        self._invalidate_list_screens(chat_key)
        response: CanonicalResponse = self._desk.execute(request)
        pending = self._pending_screen(state, response, request)
        if pending:
            return pending
        state.state = "cancel_result"
        lines = ["Cancel Orders"]
        if response.success:
            lines.extend(
                [
                    "",
                    "✅ Order Cancelled",
                    f"Exchange: {self._exchange_display(state.exchange)}",
                    f"Account: {state.account}",
                    f"Ticket: #{state.cancel.get('ticket')}",
                ]
            )
        else:
            lines.extend(_render_error_lines(response.error, "Cancellation failed."))
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="cancel_result",
        )

    def _handle_cancel_group_confirm(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            return self._render_cancel_orders(chat_key, refresh=False)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "tickets" and self._is_mt5(state):
            return self._render_mt5_cancel_group(chat_key)
        state = self._state_for(chat_key)
        request = self._claim_button(state.cancel, self._cancel_order_group_fields(state), suffix)
        if request is None:
            return self._stale_preview(state)
        self._invalidate_list_screens(chat_key)
        response: CanonicalResponse = self._desk.execute(request)
        pending = self._pending_screen(state, response, request)
        if pending:
            return pending
        state.state = "cancel_result"
        lines = ["Cancel Orders"]
        result = getattr(response, "cancel_group", None)
        if result is not None:
            targeted = int(
                result.requested_cancel_count
                if result.requested_cancel_count is not None
                else (result.targeted_order_count or 0)
            )
            cancelled = int(result.cancelled_order_count or 0)
            remaining = int(result.remaining_target_count or 0)
            failed = max(0, remaining)
            status = str(result.status or "").strip().lower()
            verified = bool(result.verified) and remaining == 0 and targeted > 0
            if status == "dry_run":
                title = "🧪 Cancellation Preview"
            elif verified and targeted > 0 and cancelled > 0:
                title = "✅ Orders Cancelled"
            elif cancelled > 0 and remaining > 0:
                title = "⚠️ Cancellation Unverified"
            else:
                title = "❌ Cancellation Failed"
            lines.extend([
                "",
                title,
                f"Exchange: {self._exchange_display(state.exchange)}",
                f"Account: {state.account}",
                "",
                f"{_direction_emoji(result.side)} {result.symbol} {result.side}",
                f"Targeted: {targeted}",
                f"Cancelled: {cancelled}",
                f"Remaining: {remaining}",
                f"Failed: {failed}",
                f"Verification: {'Passed' if verified else 'Failed'}",
            ])
            data = response.data if isinstance(getattr(response, "data", None), dict) else {}
            failed_rows = (data or {}).get("failed") or []
            if isinstance(failed_rows, list) and failed_rows:
                lines.append("")
                lines.append("Failed tickets:")
                for row in failed_rows:
                    if isinstance(row, dict):
                        lines.append(f"#{row.get('ticket')} {row.get('error') or ''}".rstrip())
                    else:
                        lines.append(str(row))
            if result.exchange_reason:
                lines.append(f"Reason: {result.exchange_reason}")
            unresolved = (data or {}).get("unresolved_ids") or []
            if isinstance(unresolved, list) and unresolved:
                lines.append(f"Unresolved: {len(unresolved)}")
            uncertain = (data or {}).get("uncertain_ids") or []
            if isinstance(uncertain, list) and uncertain:
                lines.append(f"Uncertain (absent, not API-acked): {len(uncertain)}")
        else:
            error = response.error
            lines.extend(_render_error_lines(error, "Cancellation failed."))
        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="cancel_result",
        )

    def _handle_cancel_result(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_cancel_orders(chat_key, refresh=True)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_cancel_orders(chat_key, refresh=True)

    # -- positions & orders screen --------------------------------------

    def _store_position_snapshot(self, chat_key: Tuple[Any, ...], response: CanonicalResponse) -> List[Any]:
        state = self._state_for(chat_key)
        positions = list(response.positions or [])
        state.positions = [pos.to_dict() if hasattr(pos, "to_dict") else dict(pos) for pos in positions]  # type: ignore[arg-type]
        data = response.data if isinstance(getattr(response, "data", None), dict) else {}
        state.position_legs = list((data or {}).get("position_legs") or [])
        return positions

    def _pending_orders_unimplemented(self, response: CanonicalResponse) -> bool:
        data = response.data if isinstance(getattr(response, "data", None), dict) else {}
        flag = str((data or {}).get("pending_orders") or "").strip().upper()
        return flag in {"NOT_IMPLEMENTED", "UNSUPPORTED"}

    def _render_positions_orders(
        self,
        chat_key: Tuple[Any, ...],
        refresh: bool,
    ) -> Screen:
        state = self._state_for(chat_key)
        if not refresh:
            cached = self._cached_list_screen(chat_key, "positions_orders")
            if cached is not None:
                logger.info("trade wizard cache hit screen=positions_orders")
                return cached
        state.state = "positions_orders"
        exchange = state.exchange or ""
        account = state.account or ""
        request = {
            "operation": "positions_orders",
            "exchange": exchange,
            "account": account,
        }
        t0 = time.perf_counter()
        response: CanonicalResponse = self._desk.execute(request)
        logger.info(
            "trade wizard fetch screen=positions_orders account=%s elapsed_ms=%.0f success=%s",
            account,
            (time.perf_counter() - t0) * 1000,
            bool(response.success),
        )
        header = f"📋 Open Orders & 💼 Positions — {exchange} / {account}"
        buttons: List[List[Dict[str, str]]] = []
        if response.success:
            positions = self._store_position_snapshot(chat_key, response)
            order_groups = response.order_groups or []
            lines: List[str] = [header, "", "Current Positions", ""]

            if positions:
                for position in positions:
                    if _position_field(position, "count") is not None:
                        lines.append(_position_group_summary_line(position))
                        lines.append("")
                        buttons.append([
                            _button_row(
                                _position_group_button_text(position),
                                f"position:{getattr(position, 'symbol', '')}:{getattr(position, 'side', '')}",
                            )
                        ])
                    else:
                        lines.append(
                            " ".join(
                                [
                                    f"{_direction_emoji(position.side)} {position.symbol}",
                                ]
                            )
                        )
                        lines.append(
                            " ".join(
                                [
                                    f"Size: {_display_or_dash(position.size)}",
                                    f"Entry: {_display_or_dash(position.entry_price)}",
                                    f"PnL: {_pnl_format(position.pnl)}",
                                    f"TP: {_display_protection(position.tp, getattr(position, 'tp_count', None))}",
                                    f"SL: {_display_protection(position.sl, getattr(position, 'sl_count', None))}",
                                ]
                            )
                        )
                        lines.append("")
            else:
                lines.append("No open positions.")
                lines.append("")

            if self._pending_orders_unimplemented(response):
                lines.append("Pending orders: not implemented")
            else:
                lines.append(f"Open orders: {response.open_order_count or 0}")
                if order_groups:
                    for group in order_groups:
                        lines.append(_order_group_summary_line(group))
                else:
                    lines.append("No open orders.")

            text = "\n".join(lines).rstrip()
        else:
            err_code = response.error.code if response.error else "POSITIONS_ORDERS_UNAVAILABLE"
            err_msg = response.error.message if response.error else "Positions and orders unavailable."
            reason_line = None
            if response.error is not None:
                reason_text = getattr(response.error, "exchange_reason", None)
                if isinstance(reason_text, str) and reason_text.strip():
                    reason_line = f"Reason: {reason_text}"
            lines = [header, "", f"Error: {err_msg}"]
            if reason_line is not None:
                lines.append(reason_line)
            lines.append(f"({err_code})")
            text = "\n".join(lines)
        buttons.append([_button_row(*BUTTON_REFRESH)])
        buttons.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        screen = Screen(
            text=text,
            buttons=buttons,
            state="positions_orders",
        )
        state.menu_cache.pop("cancel_orders", None)
        return self._store_list_screen(
            chat_key,
            "positions_orders",
            screen,
            positions=list(state.positions or []),
            position_legs=list(state.position_legs or []),
        )

    def _handle_positions_orders(
        self,
        chat_key: Tuple[Any, ...],
        suffix: str,
    ) -> Screen:
        if suffix == "refresh":
            return self._render_positions_orders(chat_key, refresh=True)
        if suffix == "back":
            state = self._state_for(chat_key)
            state.account = None
            return self._render_select_account(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix.startswith("position:"):
            position = self._selected_position(chat_key, suffix)
            if position is not None:
                return self._render_position_group(chat_key, position, origin="positions_orders")
        return self._render_positions_orders(chat_key, refresh=False)

    def _render_positions_management(self, chat_key: Tuple[Any, ...], refresh: bool) -> Screen:
        state = self._state_for(chat_key)
        if not refresh:
            cached = self._cached_list_screen(chat_key, "positions_management")
            if cached is not None:
                logger.info("trade wizard cache hit screen=positions_management")
                return cached
        state.state = "positions_management"
        state.flow = "positions_management"
        state.position.clear()
        state.order.clear()
        exchange = state.exchange or ""
        account = state.account or ""
        t0 = time.perf_counter()
        response: CanonicalResponse = self._desk.execute(
            {
                "operation": "positions_management",
                "exchange": exchange,
                "account": account,
            }
        )
        logger.info(
            "trade wizard fetch screen=positions_management account=%s elapsed_ms=%.0f success=%s",
            account,
            (time.perf_counter() - t0) * 1000,
            bool(response.success),
        )
        header = f"💼 Positions Management — {exchange} / {account}"
        if response.success:
            positions = self._store_position_snapshot(chat_key, response)
            lines: List[str] = [header, "", "Current Positions", ""]
            buttons: List[List[Dict[str, str]]] = []
            if positions:
                for position in positions:
                    side = str(getattr(position, "side", "")).strip().lower()
                    symbol = str(getattr(position, "symbol", "")).strip()
                    if _position_field(position, "count") is not None:
                        lines.extend([_position_group_summary_line(position), ""])
                        buttons.append([
                            _button_row(_position_group_button_text(position), f"position:{symbol}:{side}"),
                        ])
                    else:
                        lines.extend(
                            [
                                f"{_direction_emoji(side)} {symbol}",
                                (
                                    f"Size: {_display_or_dash(getattr(position, 'size', None))}"
                                    f"  Entry: {_display_or_dash(getattr(position, 'entry_price', None))}"
                                    f"  PnL: {_pnl_format(getattr(position, 'pnl', None))}"
                                ),
                                f"TP: {_display_protection(getattr(position, 'tp', None), getattr(position, 'tp_count', None))}",
                                f"SL: {_display_protection(getattr(position, 'sl', None), getattr(position, 'sl_count', None))}",
                                "",
                            ]
                        )
                        buttons.append([
                            _button_row(f"{_direction_emoji(side)} {symbol} {side.title()}", f"position:{symbol}:{side}"),
                        ])
            else:
                lines.append("No open positions.")
                lines.append("")
            if self._is_mt5(state):
                buttons.append([_button_row(*BUTTON_REFRESH)])
            buttons.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
            screen = Screen(text="\n".join(lines).rstrip(), buttons=buttons, state="positions_management")
            return self._store_list_screen(
                chat_key,
                "positions_management",
                screen,
                positions=list(state.positions or []),
                position_legs=list(state.position_legs or []),
            )

        err_code = response.error.code if response.error else "POSITIONS_UNAVAILABLE"
        err_msg = response.error.message if response.error else "Positions unavailable."
        reason_line = None
        if response.error is not None:
            reason_text = getattr(response.error, "exchange_reason", None)
            if isinstance(reason_text, str) and reason_text.strip():
                reason_line = f"Reason: {reason_text}"
        lines = [header, "", f"Error: {err_msg}"]
        if reason_line is not None:
            lines.append(reason_line)
        lines.append(f"({err_code})")
        screen = Screen(
            text="\n".join(lines),
            buttons=[
                [_button_row(*BUTTON_REFRESH)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="positions_management",
        )
        return self._store_list_screen(chat_key, "positions_management", screen)

    def _selected_position(self, chat_key: Tuple[Any, ...], suffix: str = "") -> Optional[Dict[str, Any]]:
        state = self._state_for(chat_key)
        if suffix.startswith("position:"):
            # Parse symbol/side from the RIGHT so HIP-3 route symbols that
            # contain a colon (e.g. "xyz:GOLD") survive intact. The callback
            # format is unchanged: "position:{symbol}:{side}".
            payload = suffix[len("position:"):]
            symbol, separator, side = payload.rpartition(":")
            if separator:
                symbol = symbol.strip().upper()
                side = side.strip().lower()
                for position in state.positions:
                    if str(position.get("symbol", "")).strip().upper() == symbol and str(position.get("side", "")).strip().lower() == side:
                        return dict(position)
                # A position callback that matches nothing must NEVER fall
                # through to the previously-selected position: that would
                # silently open a different position's management menu.
                logger.warning(
                    "trade wizard: position callback matched no open position "
                    "(symbol=%r side=%r); showing positions list",
                    symbol, side,
                )
                return None
            logger.warning(
                "trade wizard: malformed position callback (no side separator): %r",
                suffix,
            )
            return None
        current = state.position if state.position else None
        return dict(current) if current else None

    def _render_position_detail(self, chat_key: Tuple[Any, ...], position: Dict[str, Any]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "position_detail"
        state.flow = "positions_management"
        state.position = dict(position)
        symbol = str(position.get("symbol", "")).strip()
        side = str(position.get("side", "")).strip().lower()
        side_label = "Long" if side == "long" else "Short" if side == "short" else side.title()
        header = f"💼 {symbol} Position — {state.exchange} / {state.account}"
        is_group = self._is_mt5(state) and self._position_is_group(position)
        tickets = [str(t) for t in (position.get("tickets") or []) if t not in (None, "")]
        lines = [
            header,
            "",
            f"{_direction_emoji(side)} {side_label}",
            f"Size: {_display_or_dash(position.get('size'))}",
            f"Entry: {_display_or_dash(position.get('entry_price'))}",
            f"PnL: {_pnl_format(position.get('pnl'))}",
            f"TP: {_display_protection(position.get('tp'), position.get('tp_count'))}",
            f"SL: {_display_protection(position.get('sl'), position.get('sl_count'))}",
        ]
        if is_group:
            lines.extend(
                [
                    f"Positions: {position.get('count') or len(tickets)}",
                    f"Tickets: {', '.join('#' + t for t in tickets) if tickets else '—'}",
                ]
            )
        lines.extend(["", "What would you like to do?"])
        # Gate mutation buttons by agent capabilities. Empty caps (test stubs /
        # unknown desks) keep the legacy full button set so existing wizard
        # tests stay green; real agents that omit set_tp/set_sl/close_position
        # must not show those actions.
        caps = self._agent_capabilities(state.exchange)
        show_all = not caps
        show_tp = show_all or "set_tp" in caps
        show_sl = show_all or "set_sl" in caps
        show_close = show_all or "close_position" in caps
        buttons: List[List[Dict[str, str]]] = []
        action_row: List[Dict[str, str]] = []
        if show_tp:
            action_row.append(_button_row("Set/Change/Remove TP", "set_tp") if is_group else _button_row("Set TP", "set_tp"))
        if show_sl:
            action_row.append(_button_row("Set/Change/Remove SL", "set_sl") if is_group else _button_row("Set SL", "set_sl"))
        if action_row:
            buttons.append(action_row)
        if show_close:
            buttons.append([_button_row("Close All" if is_group else "Close Position", "close_position")])
        if is_group:
            buttons.append([_button_row("Individual tickets…", "tickets")])
        if not show_tp and not show_sl and not show_close:
            lines[-1] = "No position actions available on this exchange."
        buttons.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        return Screen(
            text="\n".join(lines),
            buttons=buttons,
            state="position_detail",
        )

    def _render_position_tp_input(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_tp_price"
        position = state.position
        symbol = str(position.get("symbol", "")).strip()
        side = str(position.get("side", "")).strip().lower()
        side_label = "Long" if side == "long" else "Short" if side == "short" else side.title()
        return Screen(
            text=(
                "Set Take Profit\n\n"
                f"{_direction_emoji(side)} {symbol} {side_label}\n"
                f"Current TP: {_display_protection(position.get('tp'), position.get('tp_count'))}\n\n"
                "Enter TP Price:\n"
                "Enter 0 to remove TP."
            ),
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_tp_price",
        )

    def _render_position_sl_input(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "awaiting_sl_price"
        position = state.position
        symbol = str(position.get("symbol", "")).strip()
        side = str(position.get("side", "")).strip().lower()
        side_label = "Long" if side == "long" else "Short" if side == "short" else side.title()
        return Screen(
            text=(
                "Set Stop Loss\n\n"
                f"{_direction_emoji(side)} {symbol} {side_label}\n"
                f"Current SL: {_display_protection(position.get('sl'), position.get('sl_count'))}\n\n"
                "Enter SL Price:\n"
                "Enter 0 to remove SL."
            ),
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="awaiting_sl_price",
        )

    def _render_position_tp_confirm(self, chat_key: Tuple[Any, ...], price: str) -> Screen:
        state = self._state_for(chat_key)
        state.state = "position_tp_confirm"
        position = state.position
        symbol = str(position.get("symbol", "")).strip()
        side = str(position.get("side", "")).strip().lower()
        side_label = "Long" if side == "long" else "Short" if side == "short" else side.title()
        current_tp = _display_protection(position.get("tp"), position.get("tp_count"))
        if price == "0":
            if current_tp == "—":
                return Screen(
                    text=(
                        "Set Take Profit\n\n"
                        f"{_direction_emoji(side)} {symbol} {side_label}\n"
                        f"Current TP: {current_tp}\n\n"
                        "No Take Profit was set."
                    ),
                    buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
                    state="position_tp_confirm",
                )
            confirm_label = "Confirm Remove"
            title = "⚠️ Confirm Remove Take Profit"
            new_line = f"Current TP: {current_tp}"
        else:
            confirm_label = "Confirm"
            title = "⚠️ Confirm Take Profit"
            new_line = f"New TP: {price}"
        return Screen(
            text="\n".join(
                [
                    title,
                    "",
                    f"Exchange: {state.exchange}",
                    f"Account: {state.account}",
                    f"Position: {_direction_emoji(side)} {symbol} {side_label}",
                    f"Current Size: {_display_or_dash(position.get('size'))}",
                    *self._mt5_group_confirm_lines(position),
                    f"Current TP: {current_tp}",
                    new_line,
                ]
            ),
            buttons=[
                [_button_row(confirm_label, self._preview_button(state.position, self._set_tp_fields(state)))],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="position_tp_confirm",
        )

    def _render_position_sl_confirm(self, chat_key: Tuple[Any, ...], price: str) -> Screen:
        state = self._state_for(chat_key)
        state.state = "position_sl_confirm"
        position = state.position
        symbol = str(position.get("symbol", "")).strip()
        side = str(position.get("side", "")).strip().lower()
        side_label = "Long" if side == "long" else "Short" if side == "short" else side.title()
        current_sl = _display_protection(position.get("sl"), position.get("sl_count"))
        if price == "0":
            if current_sl == "—":
                return Screen(
                    text=(
                        "Set Stop Loss\n\n"
                        f"{_direction_emoji(side)} {symbol} {side_label}\n"
                        f"Current SL: {current_sl}\n\n"
                        "No Stop Loss was set."
                    ),
                    buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
                    state="position_sl_confirm",
                )
            confirm_label = "Confirm Remove"
            title = "⚠️ Confirm Remove Stop Loss"
            new_line = f"Current SL: {current_sl}"
        else:
            confirm_label = "Confirm"
            title = "⚠️ Confirm Stop Loss"
            new_line = f"New SL: {price}"
        return Screen(
            text="\n".join(
                [
                    title,
                    "",
                    f"Exchange: {state.exchange}",
                    f"Account: {state.account}",
                    f"Position: {_direction_emoji(side)} {symbol} {side_label}",
                    f"Current Size: {_display_or_dash(position.get('size'))}",
                    *self._mt5_group_confirm_lines(position),
                    f"Current SL: {current_sl}",
                    new_line,
                ]
            ),
            buttons=[
                [_button_row(confirm_label, self._preview_button(state.position, self._set_sl_fields(state)))],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="position_sl_confirm",
        )

    def _render_position_close_confirm(self, chat_key: Tuple[Any, ...]) -> Screen:
        state = self._state_for(chat_key)
        state.state = "position_close_confirm"
        position = state.position
        symbol = str(position.get("symbol", "")).strip()
        side = str(position.get("side", "")).strip().lower()
        side_label = "Long" if side == "long" else "Short" if side == "short" else side.title()
        extra = self._mt5_group_confirm_lines(position)
        close_label = "This will close ALL tickets in this group." if extra else "This will close the entire current position."
        return Screen(
            text="\n".join(
                [
                    "⚠️ Confirm Close All" if extra else "⚠️ Confirm Close Position",
                    "",
                    f"Exchange: {state.exchange}",
                    f"Account: {state.account}",
                    "",
                    f"{_direction_emoji(side)} {symbol} {side_label}",
                    f"Displayed Size: {_display_or_dash(position.get('size'))}",
                    *extra,
                    "",
                    close_label,
                ]
            ),
            buttons=[
                [_button_row("Confirm Close", self._preview_button(state.position, self._close_position_fields(state)))],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="position_close_confirm",
        )

    def _render_position_action_result(self, chat_key: Tuple[Any, ...], response: CanonicalResponse, operation: str) -> Screen:
        state = self._state_for(chat_key)
        action = getattr(response, "position_action", None)
        action_dict = action.to_dict() if action is not None and hasattr(action, "to_dict") else (dict(action) if isinstance(action, dict) else {})
        action_dict["operation"] = operation
        action_dict["return_target"] = "positions_management" if operation == "close_position" or self._is_mt5(state) else "position_detail"
        state.position_action = action_dict
        state.state = "position_action_result"

        symbol = str(action_dict.get("symbol") or state.position.get("symbol") or "").strip()
        lines: List[str] = []
        error = response.error
        error_code = str((error.get("code") if isinstance(error, dict) else getattr(error, "code", "")) or "")
        verification_pending = bool(action_dict) and (
            response.success or error_code.endswith("_VERIFICATION_PENDING")
        )
        if verification_pending:
            verified = bool(action_dict.get("verified"))
            if verified:
                if operation == "set_tp":
                    lines.append("✅ Take Profit Updated" if not action_dict.get("removed") else "✅ Take Profit Removed")
                elif operation == "set_sl":
                    lines.append("✅ Stop Loss Updated" if not action_dict.get("removed") else "✅ Stop Loss Removed")
                else:
                    lines.append("✅ Position Closed")
            else:
                if operation == "set_tp":
                    lines.append("⚠️ Take Profit Updated — Verification Pending" if not action_dict.get("removed") else "⚠️ Take Profit Removed — Verification Pending")
                elif operation == "set_sl":
                    lines.append("⚠️ Stop Loss Updated — Verification Pending" if not action_dict.get("removed") else "⚠️ Stop Loss Removed — Verification Pending")
                else:
                    lines.append("⚠️ Position Closed — Verification Pending")
            lines.extend([
                "",
                f"Exchange: {state.exchange}",
                f"Account: {state.account}",
                f"Symbol: {symbol}",
            ])
            if action_dict.get("price") is not None:
                label = "TP" if operation == "set_tp" else "SL"
                lines.append(f"{label}: {_display_or_dash(action_dict.get('price'))}")
            if action_dict.get("current_side") is not None:
                lines.append(f"Side: {str(action_dict.get('current_side')).title()}")
            if action_dict.get("current_size") is not None:
                lines.append(f"Size: {_display_or_dash(action_dict.get('current_size'))}")
            if action_dict.get("message"):
                lines.append(str(action_dict.get("message")))
            lines.append(f"Verified: {'Passed' if verified else 'Pending'}")
            if not verified:
                lines.append(f"Status: {str(action_dict.get('status') or 'pending').title()}")
            data = response.data if isinstance(getattr(response, "data", None), dict) else {}
            if isinstance(data, dict):
                targeted = data.get("targeted")
                succeeded = data.get("succeeded")
                if targeted is not None:
                    lines.append(f"Targeted: {targeted}")
                if succeeded is not None:
                    lines.append(f"Succeeded: {succeeded}")
                failed_rows = data.get("failed") or []
                if isinstance(failed_rows, list) and failed_rows:
                    lines.append("Failed tickets:")
                    for row in failed_rows:
                        if isinstance(row, dict):
                            lines.append(f"#{row.get('ticket')} {row.get('error') or ''} retcode={row.get('retcode')}".rstrip())
                        else:
                            lines.append(str(row))
                if data.get("exchange_reason"):
                    lines.append(f"Reason: {data.get('exchange_reason')}")
        else:
            title = "Position Action Failed"
            if operation == "set_tp":
                title = "Take Profit Failed"
            elif operation == "set_sl":
                title = "Stop Loss Failed"
            elif operation == "close_position":
                title = "Close Position Failed"
            lines.extend([title, ""])
            lines.extend(_render_error_lines(error, "Position action failed."))

        return Screen(
            text="\n".join(lines).rstrip(),
            buttons=[[_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)]],
            state="position_action_result",
        )

    def _handle_positions_management(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            state.account = None
            return self._render_select_account(chat_key)
        if suffix == "refresh":
            return self._render_positions_management(chat_key, refresh=True)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix.startswith("position:"):
            position = self._selected_position(chat_key, suffix)
            if position is not None:
                if self._is_mt5(state) and self._position_is_group(position):
                    return self._render_position_detail(chat_key, position)
                if self._position_is_group(position):
                    return self._render_position_group(chat_key, position, origin="positions_management")
                return self._render_position_detail(chat_key, self._position_with_ticket(position))
        return self._render_positions_management(chat_key, refresh=False)

    def _position_is_group(self, position: Mapping[str, Any]) -> bool:
        tickets = position.get("tickets") if isinstance(position, dict) else None
        if isinstance(tickets, list) and len(tickets) > 1:
            return True
        try:
            return int(position.get("count") or 0) > 1
        except Exception:
            return False

    def _mt5_group_confirm_lines(self, position: Mapping[str, Any]) -> List[str]:
        tickets = [str(t) for t in (position.get("tickets") or []) if t not in (None, "")]
        if not self._position_is_group(position) and len(tickets) <= 1:
            return []
        return [
            f"Positions: {position.get('count') or len(tickets)}",
            f"Total lots: {_display_or_dash(position.get('size'))}",
            f"Tickets: {', '.join('#' + t for t in tickets) if tickets else '—'}",
        ]

    def _position_request_tickets(self, state: WizardState) -> List[Any]:
        tickets = list(state.position.get("tickets") or [])
        if len(tickets) > 1:
            return tickets
        return []

    def _position_with_ticket(self, position: Mapping[str, Any]) -> Dict[str, Any]:
        row = dict(position)
        if row.get("ticket") not in (None, ""):
            return row
        tickets = row.get("tickets") or []
        if isinstance(tickets, list) and len(tickets) == 1:
            row["ticket"] = tickets[0]
        return row

    def _leg_rows_for_group(self, chat_key: Tuple[Any, ...], group: Mapping[str, Any]) -> List[Dict[str, Any]]:
        state = self._state_for(chat_key)
        symbol = str(group.get("symbol") or "").strip()
        side = str(group.get("side") or "").strip().lower()
        legs = []
        for leg in state.position_legs:
            if str(leg.get("symbol") or "").strip() != symbol:
                continue
            if str(leg.get("side") or "").strip().lower() != side:
                continue
            legs.append(dict(leg))
        if legs:
            return legs
        tickets = group.get("tickets") or []
        return [{"ticket": ticket, "symbol": symbol, "side": side} for ticket in tickets]

    def _render_position_group(
        self,
        chat_key: Tuple[Any, ...],
        group: Mapping[str, Any],
        origin: str,
    ) -> Screen:
        state = self._state_for(chat_key)
        state.state = "position_group"
        state.position_group = dict(group)
        state.position_group["_origin"] = origin
        exchange = state.exchange or ""
        account = state.account or ""
        lines = [
            f"💼 {group.get('symbol')} Positions — {exchange} / {account}",
            "",
            _position_group_summary_line(group),
            "",
            "Select a position:",
        ]
        buttons: List[List[Dict[str, str]]] = []
        for leg in self._leg_rows_for_group(chat_key, group):
            ticket = leg.get("ticket")
            size = str(leg.get("size") or "").strip()
            entry = str(leg.get("entry_price") or "").strip()
            label = f"#{ticket} {_direction_emoji(leg.get('side') or group.get('side'))} {size} @ {entry}".strip()
            leg_pnl = leg.get("pnl")
            if leg_pnl not in (None, ""):
                label = f"{label}  pnl {_pnl_format(leg_pnl)}"
            buttons.append([_button_row(label, f"leg:{ticket}")])
        buttons.append([_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)])
        return Screen(text="\n".join(lines).rstrip(), buttons=buttons, state="position_group")

    def _handle_position_group(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        origin = str(state.position_group.get("_origin") or "positions_management")
        if suffix == "back":
            if origin == "group_actions":
                group = dict(state.position_group)
                group.pop("_origin", None)
                return self._render_position_detail(chat_key, group)
            if origin == "positions_orders":
                return self._render_positions_orders(chat_key, refresh=False)
            return self._render_positions_management(chat_key, refresh=False)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix.startswith("leg:"):
            raw = suffix.split(":", 1)[1]
            ticket: Any = int(raw) if raw.isdigit() else raw
            group = state.position_group
            leg = next(
                (
                    item
                    for item in self._leg_rows_for_group(chat_key, group)
                    if item.get("ticket") == ticket or str(item.get("ticket")) == str(ticket)
                ),
                {"ticket": ticket, "symbol": group.get("symbol"), "side": group.get("side")},
            )
            detail = dict(group)
            detail.update(leg)
            detail["ticket"] = ticket
            detail["count"] = 1
            return self._render_position_detail(chat_key, detail)
        return self._render_position_group(chat_key, state.position_group, origin=origin)

    def _handle_position_detail(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            if state.position_group:
                return self._render_position_group(
                    chat_key,
                    state.position_group,
                    origin=str(state.position_group.get("_origin") or "positions_management"),
                )
            return self._render_positions_management(chat_key, refresh=False)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        if suffix == "set_tp":
            return self._render_position_tp_input(chat_key)
        if suffix == "set_sl":
            return self._render_position_sl_input(chat_key)
        if suffix == "close_position":
            return self._render_position_close_confirm(chat_key)
        if suffix == "tickets":
            return self._render_position_group(chat_key, state.position, origin="group_actions")
        if suffix == "confirm":
            return self._render_position_detail(chat_key, state.position)
        return self._render_position_detail(chat_key, state.position)

    def _handle_position_tp_input(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_position_detail(chat_key, self._selected_position(chat_key) or self._state_for(chat_key).position)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_position_tp_input(chat_key)

    def _handle_position_tp_confirm(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_position_detail(chat_key, self._selected_position(chat_key) or self._state_for(chat_key).position)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        state = self._state_for(chat_key)
        request = self._claim_button(state.position, self._set_tp_fields(state), suffix)
        if request is None:
            return self._stale_preview(state)
        self._invalidate_list_screens(chat_key)
        response: CanonicalResponse = self._desk.execute(request)
        pending = self._pending_screen(state, response, request)
        if pending:
            return pending
        return self._render_position_action_result(chat_key, response, "set_tp")

    def _handle_position_sl_input(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_position_detail(chat_key, self._selected_position(chat_key) or self._state_for(chat_key).position)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_position_sl_input(chat_key)

    def _handle_position_sl_confirm(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_position_detail(chat_key, self._selected_position(chat_key) or self._state_for(chat_key).position)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        state = self._state_for(chat_key)
        request = self._claim_button(state.position, self._set_sl_fields(state), suffix)
        if request is None:
            return self._stale_preview(state)
        self._invalidate_list_screens(chat_key)
        response: CanonicalResponse = self._desk.execute(request)
        pending = self._pending_screen(state, response, request)
        if pending:
            return pending
        return self._render_position_action_result(chat_key, response, "set_sl")

    def _handle_position_close_confirm(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        if suffix == "back":
            return self._render_position_detail(chat_key, self._selected_position(chat_key) or self._state_for(chat_key).position)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        state = self._state_for(chat_key)
        request = self._claim_button(state.position, self._close_position_fields(state), suffix)
        if request is None:
            return self._stale_preview(state)
        self._invalidate_list_screens(chat_key)
        response: CanonicalResponse = self._desk.execute(request)
        pending = self._pending_screen(state, response, request)
        if pending:
            return pending
        return self._render_position_action_result(chat_key, response, "close_position")

    def _handle_position_action_result(self, chat_key: Tuple[Any, ...], suffix: str) -> Screen:
        state = self._state_for(chat_key)
        if suffix == "back":
            if str(state.position_action.get("return_target") or "") == "positions_management":
                return self._render_positions_management(chat_key, refresh=True)
            return self._render_position_detail(chat_key, self._selected_position(chat_key) or state.position)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_positions_management(chat_key, refresh=True)

    # -- balance screen --------------------------------------------------

    def _render_balance(
        self,
        chat_key: Tuple[Any, ...],
        refresh: bool,
    ) -> Screen:
        state = self._state_for(chat_key)
        state.state = "balance"
        exchange = state.exchange or ""
        account = state.account or ""
        request = {
            "operation": "balance",
            "exchange": exchange,
            "account": account,
        }
        response: CanonicalResponse = self._desk.execute(request)
        if response.success and response.balance is not None:
            value = response.balance.value
            unit = response.balance.unit
            lines = [
                "Balance",
                "",
                f"Exchange: {exchange}",
                f"Account: {account}",
                "",
                f"Balance: {value} {unit}",
            ]
            summary = getattr(response, "portfolio_summary", None)
            if summary is not None:
                summary_unit = str(getattr(summary, "unit", unit) or unit)
                lines.extend(
                    [
                        "",
                        f"Account Value: {_display_or_dash(getattr(summary, 'account_value', None))} {summary_unit}",
                        f"Withdrawable: {_display_or_dash(getattr(summary, 'withdrawable', None))} {summary_unit}",
                        f"Margin Used: {_display_or_dash(getattr(summary, 'margin_used', None))} {summary_unit}",
                        f"Total Position Value: {_display_or_dash(getattr(summary, 'total_position_value', None))} {summary_unit}",
                    ]
                )
            positions = response.positions or []
            if positions:
                lines.extend(["", "Open Positions", ""])
                for position in positions:
                    lines.append(f"{_direction_emoji(position.side)} {position.symbol}")
                    lines.append(
                        " ".join(
                            [
                                f"Size: {_display_or_dash(position.size)}",
                                f"Entry: {_display_or_dash(position.entry_price)}",
                                f"PnL: {_pnl_format(position.pnl)}",
                                f"TP: {_display_protection(position.tp, getattr(position, 'tp_count', None))}",
                                f"SL: {_display_protection(position.sl, getattr(position, 'sl_count', None))}",
                            ]
                        )
                    )
                    lines.append("")
            text = "\n".join(lines).rstrip() + "\n"
        else:
            err_code = response.error.code if response.error else "BALANCE_UNAVAILABLE"
            err_msg = response.error.message if response.error else "Balance unavailable."
            reason_line = None
            if response.error is not None:
                reason_text = getattr(response.error, "exchange_reason", None)
                if isinstance(reason_text, str) and reason_text.strip():
                    reason_line = f"Reason: {reason_text}"
            lines = [
                "Balance",
                "",
                f"Exchange: {response.exchange}",
                f"Account: {response.account}",
                "",
                f"Error: {err_msg}",
            ]
            if reason_line is not None:
                lines.append(reason_line)
            lines.append(f"({err_code})")
            text = "\n".join(lines)
        return Screen(
            text=text,
            buttons=[
                [_button_row(*BUTTON_REFRESH)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="balance",
        )

    def _handle_balance(
        self,
        chat_key: Tuple[Any, ...],
        suffix: str,
    ) -> Screen:
        if suffix == "refresh":
            return self._render_balance(chat_key, refresh=True)
        if suffix == "back":
            state = self._state_for(chat_key)
            state.account = None
            return self._render_select_account(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_balance(chat_key, refresh=False)

    # -- summative report (all exchanges / accounts) --------------------

    def _render_legacy_summative_report(
        self,
        chat_key: Tuple[Any, ...],
        refresh: bool,
    ) -> Screen:
        """Cross-exchange snapshot: summed balances + all open positions.

        Read-only. Walks every discovered exchange/account via the desk's
        canonical ``balance`` and ``positions_orders`` ops. Failures on a
        single account are listed without aborting the rest.
        """
        del refresh  # always live-fetch; kept for Refresh button parity
        state = self._state_for(chat_key)
        state.state = "summative_report"
        # Report is venue-agnostic; clear single-venue selection so Back
        # returns cleanly to the exchange picker.
        state.exchange = None
        state.account = None

        balance_by_unit: Dict[str, Decimal] = {}
        account_value_by_unit: Dict[str, Decimal] = {}
        per_account_lines: List[str] = []
        position_lines: List[str] = []
        position_net: Dict[Tuple[str, str], Decimal] = {}  # (symbol, side) -> size
        pnl_total = Decimal("0")
        pnl_any = False
        errors: List[str] = []
        accounts_ok = 0
        accounts_seen = 0

        exchanges = list(self._desk.list_exchanges() or [])
        for exchange in exchanges:
            try:
                accounts = list(self._desk.list_accounts(exchange) or [])
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{exchange}: list_accounts failed ({exc})")
                continue
            for entry in accounts:
                alias, label = _account_option_parts(entry)
                if not alias:
                    continue
                accounts_seen += 1
                display_name = label or alias
                bal_value: Optional[Decimal] = None
                bal_unit = "USDT"
                acct_value: Optional[Decimal] = None

                try:
                    bal_resp: CanonicalResponse = self._desk.execute(
                        {
                            "operation": "balance",
                            "exchange": exchange,
                            "account": alias,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{exchange}/{display_name}: balance error ({exc})")
                    bal_resp = None  # type: ignore[assignment]

                if bal_resp is not None and bal_resp.success and bal_resp.balance is not None:
                    bal_value = _wizard_decimal(bal_resp.balance.value)
                    bal_unit = str(bal_resp.balance.unit or "USDT").strip() or "USDT"
                    if bal_value is not None:
                        balance_by_unit[bal_unit] = balance_by_unit.get(bal_unit, Decimal("0")) + bal_value
                    summary = getattr(bal_resp, "portfolio_summary", None)
                    if summary is not None:
                        acct_value = _wizard_decimal(getattr(summary, "account_value", None))
                        sum_unit = str(getattr(summary, "unit", None) or bal_unit).strip() or bal_unit
                        if acct_value is not None:
                            account_value_by_unit[sum_unit] = (
                                account_value_by_unit.get(sum_unit, Decimal("0")) + acct_value
                            )
                    accounts_ok += 1
                elif bal_resp is not None and not bal_resp.success:
                    err = bal_resp.error
                    msg = getattr(err, "message", None) or "balance unavailable"
                    errors.append(f"{exchange}/{display_name}: {msg}")

                try:
                    pos_resp: CanonicalResponse = self._desk.execute(
                        {
                            "operation": "positions_orders",
                            "exchange": exchange,
                            "account": alias,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{exchange}/{display_name}: positions error ({exc})")
                    pos_resp = None  # type: ignore[assignment]

                positions = []
                if pos_resp is not None and pos_resp.success:
                    positions = list(pos_resp.positions or [])
                elif pos_resp is not None and not pos_resp.success:
                    err = pos_resp.error
                    msg = getattr(err, "message", None) or "positions unavailable"
                    # Avoid duplicate noise if balance already failed hard.
                    errors.append(f"{exchange}/{display_name}: positions {msg}")

                bal_txt = (
                    f"{_format_money(bal_value)} {bal_unit}"
                    if bal_value is not None
                    else "—"
                )
                if acct_value is not None:
                    bal_txt += f" (AV {_format_money(acct_value)})"
                per_account_lines.append(f"• {exchange} / {display_name}: {bal_txt}")

                for position in positions:
                    symbol = str(getattr(position, "symbol", "") or "").strip() or "?"
                    side = str(getattr(position, "side", "") or "").strip().lower() or "?"
                    size_d = _wizard_decimal(getattr(position, "size", None))
                    pnl_d = _wizard_decimal(getattr(position, "pnl", None))
                    if size_d is not None and size_d != 0:
                        key = (symbol.upper(), side)
                        position_net[key] = position_net.get(key, Decimal("0")) + size_d
                    if pnl_d is not None:
                        pnl_total += pnl_d
                        pnl_any = True
                    position_lines.append(
                        " ".join(
                            [
                                f"{_direction_emoji(side)} {exchange}/{display_name}",
                                symbol,
                                f"sz {_display_or_dash(getattr(position, 'size', None))}",
                                f"@ {_display_or_dash(getattr(position, 'entry_price', None))}",
                                f"PnL {_pnl_format(getattr(position, 'pnl', None))}",
                            ]
                        )
                    )

        lines: List[str] = [
            "📊 Summative Report",
            "",
            f"Accounts scanned: {accounts_ok}/{accounts_seen}"
            if accounts_seen
            else "Accounts scanned: 0",
            "",
            "Balances (sum by unit)",
        ]
        if balance_by_unit:
            for unit in sorted(balance_by_unit.keys()):
                lines.append(f"• {unit}: {_format_money(balance_by_unit[unit])}")
        else:
            lines.append("• No balances available.")

        if account_value_by_unit:
            lines.append("")
            lines.append("Account value (sum by unit)")
            for unit in sorted(account_value_by_unit.keys()):
                lines.append(f"• {unit}: {_format_money(account_value_by_unit[unit])}")

        lines.extend(["", "Per account"])
        if per_account_lines:
            lines.extend(per_account_lines)
        else:
            lines.append("• No configured accounts.")

        lines.extend(["", "Open positions (all venues)"])
        if position_lines:
            lines.extend(position_lines)
            if position_net:
                lines.extend(["", "Position size net by symbol/side"])
                for (symbol, side), size in sorted(position_net.items()):
                    lines.append(
                        f"{_direction_emoji(side)} {symbol} {side}: {_display_or_dash(format(size, 'f'))}"
                    )
            if pnl_any:
                lines.append("")
                lines.append(f"Total unrealized PnL (reported): {_pnl_format(pnl_total)}")
        else:
            lines.append("No open positions.")

        if errors:
            lines.extend(["", "Issues"])
            # Cap error noise for Telegram length.
            for err_line in errors[:12]:
                lines.append(f"• {err_line}")
            if len(errors) > 12:
                lines.append(f"• …and {len(errors) - 12} more")

        text = "\n".join(lines).rstrip()
        # Telegram hard limit ~4096; keep a safety margin for markdown/wrapping.
        if len(text) > 3800:
            text = text[:3750].rstrip() + "\n\n…truncated. Refresh or open per-exchange views for detail."

        return Screen(
            text=text,
            buttons=[
                [_button_row(*BUTTON_REFRESH)],
                [_button_row(*BUTTON_BACK), _button_row(*BUTTON_EXIT)],
            ],
            state="summative_report",
        )

    def _handle_legacy_summative_report(
        self,
        chat_key: Tuple[Any, ...],
        suffix: str,
    ) -> Screen:
        if suffix == "refresh":
            return self._render_summative_report(chat_key, refresh=True)
        if suffix == "back":
            return self._render_select_exchange(chat_key)
        if suffix == "exit":
            self.reset(chat_key)
            return Screen(text="Trade closed.", buttons=[], state="closed")
        return self._render_summative_report(chat_key, refresh=False)

    def _render_summative_report(
        self,
        chat_key: Tuple[Any, ...],
        refresh: bool,
        progress_sink: Optional[Any] = None,
    ) -> Screen:
        """Render the delegated read-only portfolio report menu.

        ``progress_sink`` may be passed by the caller (typically a
        Telegram adapter) to stream progress frames while the snapshot
        fetch runs.  The wizard stays transport-agnostic; the sink is the
        only coupling.
        """
        state = self._state_for(chat_key)
        state.state = "summative_report"
        state.exchange = None
        state.account = None
        if progress_sink is not None:
            state.report["progress_sink"] = progress_sink
        suffix = "sr:refresh" if refresh else "summative_report"
        view = summative_report_ui.handle(self._desk, state, suffix)
        return Screen(text=view.text, buttons=view.buttons, state="summative_report")

    def _handle_summative_report(
        self,
        chat_key: Tuple[Any, ...],
        suffix: str,
    ) -> Screen:
        if suffix == "back":
            return self._render_select_exchange(chat_key)
        state = self._state_for(chat_key)
        view = summative_report_ui.handle(self._desk, state, suffix)
        return Screen(text=view.text, buttons=view.buttons, state="summative_report")

    # -- aggregate TP/SL protection (Summative Report) --------------------

    def _render_summative_protection_price(
        self, chat_key: Tuple[Any, ...]
    ) -> Screen:
        """Render the protection price prompt and wait for free text."""
        state = self._state_for(chat_key)
        state.state = "summative_protection_price"
        view = summative_protection_ui.price_screen(state)
        return Screen(text=view.text, buttons=view.buttons, state="summative_protection_price")

    def _handle_summative_protection_price(
        self, chat_key: Tuple[Any, ...], text: str
    ) -> Screen:
        """Consume the entered protection price and move to the preview.

        A price of zero removes the selected protection, so it is a valid
        answer.  A negative or non-numeric answer is an explicit validation
        error and the prompt is repeated, so the user can re-enter.
        """
        state = self._state_for(chat_key)
        operation = state.report.get(summative_protection_ui.OPERATION_KEY) or "set_tp"
        leg = state.report.get(summative_protection_ui.LEG_KEY)
        raw = str(text).strip()
        state.report[summative_protection_ui.PRICE_KEY] = raw

        if not protection.is_removal(operation):
            parsed = protection.parse_price(raw)
            if parsed is None or parsed < 0:
                state.state = "summative_protection_price"
                view = (
                    summative_protection_ui.leg_price_screen(state)
                    if leg else summative_protection_ui.price_screen(state)
                )
                text_out = (
                    "⚠ That is not a valid price. Enter a positive number, "
                    "or 0 to remove the protection.\n\n" + view.text
                )
                return Screen(
                    text=text_out, buttons=view.buttons,
                    state="summative_protection_price",
                )
            if parsed == 0 and leg:
                # Zero removes the selected leg instead of setting it.  This
                # applies to the centralized leg flow only: the legacy
                # direction-then-price flow keeps its own rule that a
                # non-positive price is invalid.
                state.report[summative_protection_ui.OPERATION_KEY] = (
                    protection.OP_REMOVE_TP if leg == "tp"
                    else protection.OP_REMOVE_SL
                )
                state.report.pop(summative_protection_ui.PRICE_KEY, None)
            elif parsed == 0:
                # Legacy flow: a non-positive price is invalid.
                state.state = "summative_protection_price"
                view = summative_protection_ui.price_screen(state)
                text_out = (
                    "⚠ That is not a valid price. Enter a positive number, "
                    "or press Back.\n\n" + view.text
                )
                return Screen(
                    text=text_out, buttons=view.buttons,
                    state="summative_protection_price",
                )

        state.state = "summative_report"
        if leg:
            # The centralized workflow defaults to ALL eligible accounts, so
            # there is no separate account-selection step.  Go straight to
            # the preview, which shows every targeted account.
            view = summative_protection_ui.preview_screen(state, self._desk)
            return Screen(
                text=view.text, buttons=view.buttons, state="summative_report"
            )
        view = summative_protection_ui.accounts_screen(state)
        return Screen(text=view.text, buttons=view.buttons, state="summative_report")

    def _handle_summative_protection(
        self, chat_key: Tuple[Any, ...], suffix: str
    ) -> Screen:
        """Route a ``sr:prot:`` callback inside the wizard."""
        state = self._state_for(chat_key)
        prefix = summative_protection_ui.PROT_PREFIX + ":"
        parts = suffix[len(prefix):].split(":")
        action = parts[0] if parts else ""

        if action == "pick":
            # The picker sets the instrument and the direction; the wizard
            # must not wait for free text on this screen.
            state.state = "summative_report"
        elif action == "leg":
            # The leg price prompt awaits numeric input.
            state.state = "summative_protection_price"
            view = summative_report_ui.handle(self._desk, state, suffix)
            return Screen(
                text=view.text, buttons=view.buttons,
                state="summative_protection_price",
            )
        elif action == "price-set":
            # The price was carried by the callback.  It goes through exactly
            # the same validation and the same plan builder as the free-text
            # path, so a typed price and a submitted price cannot diverge.
            value = suffix[len(prefix) + len("price-set"):].lstrip(":")
            state.state = "summative_report"
            return self._handle_summative_protection_price(chat_key, value)
        elif action == "cancel":
            # Cancelling must release the pending numeric-input state.
            state.state = "summative_report"
            state.report.pop(summative_protection_ui.PRICE_KEY, None)
            state.report.pop(summative_protection_ui.PLAN_KEY, None)
            state.report.pop(summative_protection_ui.LEG_KEY, None)
            view = summative_report_ui.handle(self._desk, state, suffix)
            return Screen(text=view.text, buttons=view.buttons, state="summative_report")
        elif action == "dir":
            state.state = "summative_report"
        elif action == "price":
            operation = state.report.get(summative_protection_ui.OPERATION_KEY) or "set_tp"
            if protection.is_removal(operation):
                # A removal needs no price — go straight to the accounts.
                state.state = "summative_report"
                view = summative_protection_ui.accounts_screen(state)
                return Screen(
                    text=view.text, buttons=view.buttons, state="summative_report"
                )
            # The price arrives as free text — show the prompt and wait.
            return self._render_summative_protection_price(chat_key)
        elif action == "confirm":
            state.state = "summative_report"

        view = summative_report_ui.handle(self._desk, state, suffix)

        # The direction screen routes to the price prompt for a SET operation.
        # That prompt is answered by free text, so the wizard must register
        # its pending numeric-input state here — otherwise the typed price
        # is never consumed and is forwarded to the conversational AI.
        # A removal never asks for a price, so it must stay unregistered.
        if action == "dir" and self._protection_awaits_price(state):
            state.state = "summative_protection_price"
            return Screen(
                text=view.text, buttons=view.buttons,
                state="summative_protection_price",
            )

        return Screen(text=view.text, buttons=view.buttons, state="summative_report")

    @staticmethod
    def _protection_awaits_price(state: Any) -> bool:
        """True when the pending protection operation needs a typed price."""
        operation = state.report.get(summative_protection_ui.OPERATION_KEY) or "set_tp"
        return not protection.is_removal(operation)

    def _handle_summative_protection_price_callback(
        self, chat_key: Tuple[Any, ...], suffix: str
    ) -> Screen:
        """Handle a button press while the wizard awaits the typed price.

        The pending numeric-input state must be released here, otherwise a
        later free-text message would still be swallowed as a price.
        """
        state = self._state_for(chat_key)
        prefix = summative_protection_ui.PROT_PREFIX + ":"
        action = ""
        is_protection = suffix.startswith(prefix)
        if is_protection:
            action = suffix[len(prefix):].split(":")[0]

        if action == "back":
            # Leave the price prompt and drop the pending state.
            state.state = "summative_report"
            state.report.pop(summative_protection_ui.PRICE_KEY, None)
            view = summative_report_ui.handle(self._desk, state, suffix)
            return Screen(text=view.text, buttons=view.buttons, state="summative_report")

        if action == "cancel":
            # Cancelling abandons the pending operation entirely.
            state.state = "summative_report"
            state.report.pop(summative_protection_ui.PRICE_KEY, None)
            state.report.pop(summative_protection_ui.PLAN_KEY, None)
            state.report.pop(summative_protection_ui.LEG_KEY, None)
            view = summative_report_ui.handle(self._desk, state, suffix)
            return Screen(text=view.text, buttons=view.buttons, state="summative_report")

        if action in ("leg", "pick"):
            # The user navigated within the protection flow while the
            # pending-input state was still set.  Re-enter the flow with the
            # pending state released.
            state.state = "summative_report"
            state.report.pop(summative_protection_ui.PRICE_KEY, None)
            view = summative_report_ui.handle(self._desk, state, suffix)
            return Screen(text=view.text, buttons=view.buttons, state="summative_report")

        if action == "price-set":
            # The price was carried by the callback.  It goes through exactly
            # the same validation and the same plan builder as the free-text
            # path, so a typed price and a submitted price cannot diverge.
            value = suffix[len(prefix) + len("price-set"):].lstrip(":")
            state.state = "summative_report"
            return self._handle_summative_protection_price(chat_key, value)

        if is_protection and action in {"", "confirm", "preview", "acct", "price"}:
            # Re-entering the protection flow from the prompt keeps the
            # pending state (the user is still on their way to a price).
            view = summative_report_ui.handle(self._desk, state, suffix)
            if action in {"", "price"} and self._protection_awaits_price(state):
                state.state = "summative_protection_price"
                return Screen(
                    text=view.text, buttons=view.buttons,
                    state="summative_protection_price",
                )
            state.state = "summative_report"
            return Screen(text=view.text, buttons=view.buttons, state="summative_report")

        # Any other button (Back to report, Home, Refresh, a report
        # navigation) leaves the protection flow: clear the pending price
        # input so the next free-text message is not swallowed.
        state.state = "summative_report"
        state.report.pop(summative_protection_ui.PRICE_KEY, None)
        view = summative_report_ui.handle(self._desk, state, suffix)
        return Screen(text=view.text, buttons=view.buttons, state="summative_report")


# ---------------------------------------------------------------------------
# Direct-dispatch helpers — invoked by the Telegram adapter
# ---------------------------------------------------------------------------
#
# The adapter imports these two functions and calls them directly
# from its own _handle_command and _handle_callback_query paths.
# The adapter does not use a plugin-handler registry for /trade;
# the trade: callback prefix is recognized explicitly by the adapter.
#
# These helpers translate the adapter's "live object" view of a
# message / query into the wizard's chat-key abstraction, and
# dispatch the result back through the adapter's send_inline_keyboard
# helper.

_WIZARD = TradeWizard()


def _chat_key_from_message(msg: Any) -> Tuple[Any, ...]:
    """Build a stable chat key from a python-telegram-bot Message.

    Includes the thread_id so forum-topic and DM-topic users get
    separate wizard state.
    """
    if msg is None:
        return ("unknown",)
    chat = getattr(msg, "chat", None)
    chat_id = getattr(chat, "id", None) if chat is not None else None
    thread_id = getattr(msg, "message_thread_id", None)
    if chat_id is None:
        return ("unknown",)
    return (str(chat_id), thread_id) if thread_id is not None else (str(chat_id),)


def _metadata_from_message(msg: Any) -> Optional[Dict[str, Any]]:
    """Build an adapter metadata dict from a Message (for thread routing)."""
    if msg is None:
        return None
    thread_id = getattr(msg, "message_thread_id", None)
    if thread_id is None:
        return None
    return {"thread_id": thread_id}


async def handle_trade_command(adapter: Any, msg: Any) -> bool:
    """Open the trade wizard for the chat that issued /trade.

    Called by the Telegram adapter's _handle_command path BEFORE
    generic command dispatch. Returns True if the message was
    consumed by the wizard, False if it wasn't a /trade invocation
    (in which case the adapter should continue with normal
    dispatch). Wraps the wizard logic in try/except so a wizard
    bug does not break the entire adapter.
    """
    try:
        text = (getattr(msg, "text", "") or "").strip()
        if not text.startswith("/"):
            return False
        first = text.split(None, 1)[0]
        cmd_name = first.lstrip("/").split("@", 1)[0].lower()
        if cmd_name != "trade":
            return False
        from .confirmation import telegram_actor_key
        chat_key = telegram_actor_key(_WIZARD, _chat_key_from_message(msg), getattr(msg, "from_user", None))
        metadata = _metadata_from_message(msg)
        screen = _WIZARD.open(chat_key)
        chat_id = _chat_id_from_message(msg)
        if chat_id is None:
            logger.warning("trade wizard: cannot determine chat_id; skipping")
            return True  # consumed (don't fall through), but didn't render
        await _send_screen(adapter, chat_id, screen, metadata=metadata)
        logger.info(
            "trade wizard: /trade opened chat_key=%s",
            chat_key,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("trade wizard: /trade dispatch failed: %s", exc, exc_info=True)
        return False


async def render_summative_with_progress(
    adapter: Any,
    query: Any,
    chat_key: Tuple[Any, ...],
    *,
    refresh: bool = False,
) -> Screen:
    """Render the Summative Report while streaming progress to the chat.

    The wizard installs a transport-agnostic progress sink before kicking
    the snapshot fetch on a worker thread.  The sink (lazy-imported from
    ``plugins.trade.summative_progress``) edits the same message in place
    via ``query.edit_message_text``; the final view replaces the last
    progress frame once the fetch completes.

    Returns the wizard screen so the caller can render it normally.  The
    function is read-only: it never invokes exchange writes.
    """
    from plugins.trade.summative_progress import TelegramProgressSink

    state = _WIZARD._state_for(chat_key)
    state.state = "summative_report"
    state.exchange = None
    state.account = None
    sink = TelegramProgressSink(
        query=query,
        render=lambda frame: frame["text"],
    )
    state.report["progress_sink"] = sink
    return await asyncio.to_thread(_WIZARD._render_summative_report, chat_key, refresh, sink)


# Telegram constraints ------------------------------------------------------
TELEGRAM_MAX_MESSAGE_CHARS = 4096
TELEGRAM_MAX_INLINE_CALLBACK_BYTES = 64
_SUMMATIVE_SAFE_MESSAGE_CHARS = 3900
_SUMMATIVE_SAFE_CALLBACK_BYTES = 56
# Hard bound on the snapshot fetch.  A hung account, an unbounded HTTP call,
# or a worker deadlock must never leave the chat on a permanent 100% frame.
_SUMMATIVE_FETCH_TIMEOUT_SECONDS = float(__import__("os").environ.get(
    "KAM_SUMMATIVE_FETCH_TIMEOUT_S",
    "240",
))


def _validate_dashboard_for_telegram(text: str, buttons: Any) -> Tuple[str, List[List[Dict[str, str]]]]:
    """Trim a dashboard to fit Telegram's message and callback limits.

    Returns ``(text, buttons)``.  Both are guaranteed to fit; ``text`` is
    truncated only when a safety margin is breached and a "…full report…" note
    replaces the tail.
    """
    issues: List[str] = []

    if isinstance(text, str) and len(text) > _SUMMATIVE_SAFE_MESSAGE_CHARS:
        truncated = text[:_SUMMATIVE_SAFE_MESSAGE_CHARS - 80].rstrip()
        truncated += "\n\n…dashboard truncated to fit Telegram. Open By Symbol for paging."
        issues.append(f"text {len(text)} -> {len(truncated)}")
        text = truncated

    cleaned_rows: List[List[Dict[str, str]]] = []
    if isinstance(buttons, list):
        for row in buttons:
            if not isinstance(row, list):
                continue
            cleaned_row: List[Dict[str, str]] = []
            for btn in row:
                if not isinstance(btn, dict):
                    continue
                label = str(btn.get("text", ""))[:32]
                cb = str(btn.get("callback_data", ""))
                # Telegram prefixes callback_data with "trade:" so the
                # wire payload is len("trade:") + len(cb).
                wire = f"trade:{cb}"
                if len(wire.encode("utf-8")) > TELEGRAM_MAX_INLINE_CALLBACK_BYTES:
                    issues.append(f"drop callback {cb!r}")
                    continue
                if not label or not cb:
                    continue
                cleaned_row.append({"text": label, "callback_data": cb})
            if cleaned_row:
                cleaned_rows.append(cleaned_row)
    if issues:
        logger.warning(
            "summative.dashboard.truncated issues=%s", ",".join(issues)
        )
    return text, cleaned_rows


def _safe_log_exception(stage: str, exc: BaseException, *, extra: Optional[Dict[str, Any]] = None) -> None:
    """Structured diagnostic log without leaking credentials."""
    safe_extra = {k: v for k, v in (extra or {}).items()
                  if k in {"chat_key", "suffix", "stage", "elapsed_ms", "accounts_seen",
                           "accounts_ok", "snapshot_ok", "text_len", "buttons_rows"}}
    safe_extra["stage"] = stage
    safe_extra["error_type"] = type(exc).__name__
    safe_extra["error"] = str(exc)
    logger.error("summative.dispatch %s", safe_extra, exc_info=False)


async def _send_initial_progress_message(query: Any, *, chat_key: Tuple[Any, ...], suffix: str) -> bool:
    """Edit the message in place with the initial 0%% progress frame.

    Returns True on success, False if Telegram rejected the edit (the
    message may have been replaced by something else).  Never silent:
    failures are logged with the dispatch stage.
    """
    initial = (
        "🔄 Fetching positions…\n"
        "[░░░░░░░░░░] 0.0%   (0/?)"
    )
    try:
        await query.edit_message_text(text=initial, reply_markup=None)
        logger.warning(
            "summative.dispatch stage=initial_message suffix=%s chat_key=%s",
            suffix, chat_key,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        _safe_log_exception(
            "initial_message",
            exc,
            extra={"chat_key": chat_key, "suffix": suffix},
        )
        return False


def _is_summative_entry(suffix: str) -> bool:
    """Suffixes that open the snapshot-driven dashboard."""
    return suffix in {"summative_report", "sr:refresh"}


async def _safe_edit_dashboard(
    query: Any,
    text: str,
    keyboard: Any,
    *,
    chat_key: Tuple[Any, ...],
    suffix: str,
    stage: str,
) -> bool:
    """Edit the message to the rendered dashboard.  Returns True on success."""
    try:
        await query.edit_message_text(text=text, reply_markup=keyboard)
        logger.warning(
            "summative.dispatch stage=%s suffix=%s chat_key=%s text_len=%d",
            stage, suffix, chat_key, len(text or ""),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        _safe_log_exception(
            stage,
            exc,
            extra={
                "chat_key": chat_key,
                "suffix": suffix,
                "text_len": len(text or ""),
                "buttons_rows": len(keyboard.inline_keyboard) if keyboard is not None else 0,
            },
        )
        return False


async def _safe_send_fallback(
    adapter: Any,
    chat_id: Optional[str],
    text: str,
    *,
    keyboard: Any,
    metadata: Optional[Dict[str, Any]],
    chat_key: Tuple[Any, ...],
    suffix: str,
) -> bool:
    """Send a new message instead of editing.  Returns True on success."""
    if not chat_id:
        _safe_log_exception(
            "fallback_send",
            RuntimeError("no chat_id"),
            extra={"chat_key": chat_key, "suffix": suffix},
        )
        return False
    send = getattr(adapter, "send_inline_keyboard", None)
    if callable(send):
        try:
            await send(
                chat_id=chat_id,
                text=text,
                buttons=_keyboard_to_rows(keyboard) if keyboard is not None else [],
                callback_prefix="trade",
                metadata=metadata,
            )
            logger.warning(
                "summative.dispatch stage=fallback_send_ok chat_key=%s suffix=%s",
                chat_key, suffix,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _safe_log_exception(
                "fallback_send",
                exc,
                extra={"chat_key": chat_key, "suffix": suffix},
            )
    fallback = getattr(adapter, "send", None)
    if callable(fallback):
        try:
            await fallback(chat_id, text, metadata=metadata)
            logger.warning(
                "summative.dispatch stage=fallback_plain_ok chat_key=%s suffix=%s",
                chat_key, suffix,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _safe_log_exception(
                "fallback_plain",
                exc,
                extra={"chat_key": chat_key, "suffix": suffix},
            )
    return False


def _keyboard_to_rows(keyboard: Any) -> List[List[Dict[str, str]]]:
    if keyboard is None:
        return []
    rows: List[List[Dict[str, str]]] = []
    inline_keyboard = getattr(keyboard, "inline_keyboard", None)
    if isinstance(inline_keyboard, list):
        for row in inline_keyboard:
            converted: List[Dict[str, str]] = []
            for btn in row:
                text_attr = getattr(btn, "text", None)
                cb_attr = getattr(btn, "callback_data", None)
                if text_attr is None or cb_attr is None:
                    continue
                converted.append({"text": str(text_attr), "callback_data": str(cb_attr)})
            if converted:
                rows.append(converted)
    return rows


async def _send_user_facing_error(
    adapter: Any,
    query: Any,
    *,
    chat_key: Tuple[Any, ...],
    suffix: str,
) -> None:
    """Final fallback: a short message with a Home button.

    Guarantees the user is never stuck at 100% — they always see either
    the dashboard or a recoverable error.
    """
    text = (
        "⚠️ Could not update the Summative Report.\n"
        "The fetch completed but Telegram rejected the message update.\n"
        "Try /trade → Summative Report again, or Home to return."
    )
    try:
        from plugins.platforms.telegram.adapter import (
            InlineKeyboardButton,
            InlineKeyboardMarkup,
        )
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Refresh", callback_data="trade:sr:refresh"),
             InlineKeyboardButton("🏠 Home", callback_data="trade:sr:h")],
            [InlineKeyboardButton("✕ Exit", callback_data="trade:exit")],
        ])
        try:
            await query.edit_message_text(text=text, reply_markup=keyboard)
        except Exception:
            query_message = getattr(query, "message", None)
            chat_id = _chat_id_from_message(query_message)
            metadata = _metadata_from_message(query_message)
            await _safe_send_fallback(
                adapter, chat_id, text,
                keyboard=keyboard, metadata=metadata,
                chat_key=chat_key, suffix=suffix,
            )
        logger.warning(
            "summative.dispatch stage=user_error_shown chat_key=%s suffix=%s",
            chat_key, suffix,
        )
    except Exception as exc:  # noqa: BLE001
        _safe_log_exception(
            "user_error_shown",
            exc,
            extra={"chat_key": chat_key, "suffix": suffix},
        )


async def _dispatch_summative_progressively(
    adapter: Any,
    query: Any,
    chat_key: Tuple[Any, ...],
    suffix: str,
) -> None:
    """Handle the Summative Report entry via the streaming progress path.

    Lifecycle (strict):
        FETCHING  →  FINALIZING  →  COMPLETED
        - FETCHING: progress sink emits edits; the user sees the bar advance.
        - FINALIZING: sink stops accepting frames so no stale progress
          edit can overwrite the dashboard render.
        - COMPLETED: sink is dead; the dashboard is the canonical message.

    A bounded timeout guards the snapshot fetch: if the snapshot never
    completes (hung account, unbounded HTTP call, worker deadlock) the
    dispatcher renders the dashboard from whatever partial data exists
    rather than leaving the chat on a permanent 100% progress frame.
    """
    import asyncio as _asyncio
    import time as _time
    import uuid as _uuid

    t0 = _time.monotonic()
    req_id = _uuid.uuid4().hex[:12]

    def _elapsed_ms() -> int:
        return int((_time.monotonic() - t0) * 1000)

    def _trace(stage: str, **fields: Any) -> None:
        """WARNING-level so it reaches the journal (gateway logs at WARNING)."""
        parts = " ".join(f"{k}={v}" for k, v in fields.items())
        logger.warning(
            "summative.trace req=%s stage=%s elapsed_ms=%d %s",
            req_id, stage, _elapsed_ms(), parts,
        )

    state_ref = _WIZARD._state_for(chat_key)
    query_message = getattr(query, "message", None)
    message_id = getattr(query_message, "message_id", None)
    chat_id_val = None
    chat_obj = getattr(query_message, "chat", None)
    if chat_obj is not None:
        chat_id_val = getattr(chat_obj, "id", None)

    _trace(
        "callback_received",
        suffix=suffix,
        chat=str(chat_key[0])[:24] if chat_key else "",
        message_id=message_id,
    )

    refresh = suffix == "sr:refresh"
    initial_ok = await _send_initial_progress_message(
        query, chat_key=chat_key, suffix=suffix,
    )
    _trace("initial_message", ok=initial_ok)

    # Unblock the sink so a timed-out fetch can still render.
    timed_out = False
    try:
        screen = await _asyncio.wait_for(
            render_summative_with_progress(
                adapter, query, chat_key, refresh=refresh,
            ),
            timeout=_SUMMATIVE_FETCH_TIMEOUT_SECONDS,
        )
        _trace("snapshot_returned")
    except _asyncio.TimeoutError:
        timed_out = True
        _trace("snapshot_timeout", limit_s=_SUMMATIVE_FETCH_TIMEOUT_SECONDS)
        screen = _WIZARD._render_summative_report(
            chat_key, refresh=False, progress_sink=None,
        )
        _trace("snapshot_recovered_from_partial", text_len=len(screen.text))
    except Exception as exc:  # noqa: BLE001
        _safe_log_exception(
            "render_exception",
            exc,
            extra={
                "chat_key": chat_key,
                "suffix": suffix,
                "elapsed_ms": _elapsed_ms(),
            },
        )
        _trace("render_exception", error_type=type(exc).__name__)
        await _send_user_facing_error(
            adapter, query, chat_key=chat_key, suffix=suffix,
        )
        return

    # Stop the sink now: any further frame that races in will be dropped.
    try:
        state = _WIZARD._state_for(chat_key)
        summative_report_ui.begin_finalizing(state)
        # Drain any in-flight scheduled edits by giving the loop one tick.
        await _asyncio.sleep(0)
        summative_report_ui.complete_progress(state)
        sink_obj = state.report.get("progress_sink")
        _trace(
            "lifecycle_complete",
            sink_lifecycle=getattr(sink_obj, "lifecycle", "n/a"),
            sink_frames=len(getattr(sink_obj, "frames", []) or []),
        )
    except Exception as exc:  # noqa: BLE001
        _safe_log_exception(
            "lifecycle_finalize",
            exc,
            extra={"chat_key": chat_key, "suffix": suffix},
        )
        _trace("lifecycle_exception", error_type=type(exc).__name__)

    text, cleaned_rows = _validate_dashboard_for_telegram(screen.text, screen.buttons)

    from plugins.platforms.telegram.adapter import (
        InlineKeyboardButton,
        InlineKeyboardMarkup,
    )
    rows: List[List[Any]] = []
    for row in cleaned_rows:
        button_row: List[Any] = []
        for btn in row:
            label = str(btn.get("text", ""))
            suffix_data = str(btn.get("callback_data", ""))
            if not label or not suffix_data:
                continue
            button_row.append(
                InlineKeyboardButton(label, callback_data=f"trade:{suffix_data}")
            )
        if button_row:
            rows.append(button_row)
    keyboard = InlineKeyboardMarkup(rows) if rows else None

    max_cb = max(
        (len(f"trade:{b.get('callback_data', '')}".encode("utf-8"))
         for row in cleaned_rows for b in row if isinstance(b, dict)),
        default=0,
    )
    _trace(
        "final_edit_start",
        text_len=len(text),
        rows=len(rows),
        max_cb_bytes=max_cb,
        message_id=message_id,
        chat_id=chat_id_val,
        timed_out=timed_out,
    )

    edit_ok = await _safe_edit_dashboard(
        query, text, keyboard,
        chat_key=chat_key, suffix=suffix, stage="final_edit",
    )
    _trace("final_edit_done", ok=edit_ok)
    if not edit_ok:
        query_message = getattr(query, "message", None)
        chat_id = _chat_id_from_message(query_message)
        metadata = _metadata_from_message(query_message)
        _trace("fallback_send_start")
        sent = await _safe_send_fallback(
            adapter, chat_id, text,
            keyboard=keyboard, metadata=metadata,
            chat_key=chat_key, suffix=suffix,
        )
        _trace("fallback_send_done", ok=sent)
        if not sent:
            await _send_user_facing_error(
                adapter, query, chat_key=chat_key, suffix=suffix,
            )
            _trace("user_error_shown")

    logger.warning(
        "summative.dispatch stage=completed chat_key=%s suffix=%s elapsed_ms=%d initial_ok=%s edit_ok=%s",
        chat_key, suffix, int((_time.monotonic() - t0) * 1000),
        initial_ok, edit_ok,
    )


_CANCEL_PROGRESS_MIN_INTERVAL_S = 1.5

#: Minimum interval between protection progress frames.
_PROTECTION_PROGRESS_MIN_INTERVAL_S = 1.5


def _protection_progress_text(
    state: WizardState,
    *,
    phase: str = "",
    done: Optional[int] = None,
    total: Optional[int] = None,
    current: Optional[str] = None,
) -> str:
    """Render the progress line for an aggregate protection job."""
    operation = str(
        (state.report or {}).get(summative_protection_ui.OPERATION_KEY) or "set_tp"
    )
    label = summative_protection_ui.operation_label(operation)
    if phase == "read":
        head = f"⏳ {label} — re-reading live positions…"
    elif phase == "write":
        head = f"⏳ {label} — applying…"
    elif phase == "verify":
        head = f"⏳ {label} — verifying on the exchange…"
    else:
        head = f"⏳ {label}…"
    parts = [head, "Other chats stay usable."]
    if total:
        parts.append(f"{done or 0}/{total} processed")
    if current:
        parts.append(f"current: {current}")
    return "\n".join(parts)


async def _dispatch_protection_in_background(
    adapter: Any, query: Any, chat_key: Tuple[Any, ...], ident: str
) -> None:
    """Ack + ⏳ immediately; run the aggregate protection job off the update path.

    Mirrors :func:`_dispatch_cancel_group_in_background`: the Telegram
    callback is acknowledged straight away, the job runs in a worker thread
    so the event loop stays responsive, progress frames are pushed into the
    same message, and the final screen replaces it.
    """
    state = _WIZARD._state_for(chat_key)
    report = state.report or {}
    if report.get("protection_in_flight"):
        await _edit_query_text(query, "⏳ A protection job is already running in this chat.")
        return

    plan = report.get(summative_protection_ui.PLAN_KEY)
    if plan is None:
        await _edit_query_text(query, "❌ No protection plan to execute.")
        return

    from copy import deepcopy
    from dataclasses import asdict
    from .confirmation import confirmation_fingerprint
    plan = deepcopy(plan)
    job_id = plan.preview_id
    if (ident != job_id or report.get(summative_protection_ui.JOB_KEY) != job_id or
            report.get("protection_preview_hash") != confirmation_fingerprint(asdict(plan))):
        await _edit_query_text(query, "Protection preview changed or already submitted. Nothing else was sent.")
        return
    report.pop(summative_protection_ui.JOB_KEY)

    report["protection_in_flight"] = True
    await _edit_query_text(query, _protection_progress_text(state, total=plan.position_count), None)

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def on_progress(info: Any) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, dict(info or {}))
        except Exception:
            pass

    report["protection_on_progress"] = on_progress

    async def _job() -> None:
        last = 0.0
        pump_done = asyncio.Event()

        async def _pump() -> None:
            nonlocal last
            while True:
                info = await queue.get()
                if info is None:
                    pump_done.set()
                    return
                now = time.monotonic()
                done = info.get("done")
                total = info.get("total") or plan.position_count
                if (
                    now - last < _PROTECTION_PROGRESS_MIN_INTERVAL_S
                    and done not in (None, total)
                ):
                    continue
                last = now
                await _edit_query_text(
                    query,
                    _protection_progress_text(
                        state,
                        phase=str(info.get("phase") or ""),
                        done=done,
                        total=total,
                        current=info.get("current"),
                    ),
                )

        pump_task = asyncio.create_task(_pump())
        view = None
        try:
            result = await asyncio.to_thread(
                protection_exec.run_protection_job,
                _WIZARD._desk,
                plan,
                job_id=job_id,
                progress=on_progress,
            )
            view = summative_protection_ui.result_screen(
                plan, result.outcomes, result.exclusions, result.errors
            )
            report["protection_last_result"] = result
        except Exception:
            logger.exception("trade wizard: background protection job failed")
        finally:
            try:
                await queue.put(None)
                await asyncio.wait_for(pump_task, timeout=2)
            except Exception:
                pump_task.cancel()
            report["protection_in_flight"] = False
            report.pop("protection_on_progress", None)

        if view is None:
            await _edit_query_text(query, "❌ Protection job failed.")
            return

        from plugins.platforms.telegram.adapter import InlineKeyboardButton, InlineKeyboardMarkup

        rows = []
        for row in view.buttons:
            button_row = []
            for btn in row:
                if not isinstance(btn, dict):
                    continue
                label = str(btn.get("text", ""))
                suffix_data = str(btn.get("callback_data", ""))
                if not label or not suffix_data:
                    continue
                button_row.append(
                    InlineKeyboardButton(label, callback_data=f"trade:{suffix_data}")
                )
            if button_row:
                rows.append(button_row)
        keyboard = InlineKeyboardMarkup(rows) if rows else None
        try:
            await query.edit_message_text(text=view.text, reply_markup=keyboard)
        except Exception:
            query_message = getattr(query, "message", None)
            chat_id = _chat_id_from_message(query_message)
            if chat_id is not None:
                metadata = _metadata_from_message(query_message)
                await _send_screen(adapter, str(chat_id), view, metadata=metadata)

    asyncio.create_task(_job())


def _cancel_progress_text(state: WizardState, *, done: Optional[int] = None, total: Optional[int] = None) -> str:
    symbol = str(state.cancel.get("symbol") or "").strip() or "orders"
    side = str(state.cancel.get("side") or "").strip().lower()
    side_label = "BUY" if side == "buy" else "SELL" if side == "sell" else side.upper()
    group = None
    try:
        # order_count may live on the cached group details
        count = total
        if count is None:
            count = int(state.cancel.get("order_count") or 0)
        if not count:
            count = len(list(state.cancel.get("tickets") or []))
    except Exception:
        count = total or 0
    if done is None:
        return f"⏳ Cancelling {count} {symbol} {side_label} orders…\nOther chats stay usable."
    return (
        f"⏳ Cancelling {count} {symbol} {side_label} orders…\n"
        f"{done}/{count} submitted"
    )


async def _edit_query_text(query: Any, text: str, keyboard: Any = None) -> None:
    try:
        await query.edit_message_text(text=text, reply_markup=keyboard)
    except Exception:
        pass


def _aftermath_ladder_progress_text(payload: Optional[Mapping[str, Any]] = None) -> str:
    info = dict(payload or {})
    placed = int(info.get("placed") or 0)
    total = int(info.get("total") or 0)
    volume = info.get("confirmed_volume") or "0"
    target_volume = info.get("quantized_total_volume")
    status = str(info.get("status") or "waiting for exchange")
    symbol = str(info.get("symbol") or "BTC")
    batch = int(info.get("batch") or 0)
    total_batches = int(info.get("total_batches") or 0)
    child_start = info.get("child_start")
    child_end = info.get("child_end")
    elapsed = int(float(info.get("elapsed_seconds") or 0))
    percent = min(100, max(0, round(100 * placed / total))) if total else 0
    bar_fill = round(percent / 10)
    lines = [
        f"Placing ladder: {placed}/{total} ({percent}%)",
        f"[{'█' * bar_fill}{'░' * (10 - bar_fill)}]",
        f"Confirmed volume: {volume} {symbol}",
    ]
    if target_volume:
        lines.append(f"Target volume: {target_volume} {symbol}")
    if batch and total_batches:
        lines.append(f"Batch: {batch}/{total_batches}")
    if child_start is not None and child_end is not None:
        lines.append(f"Children: {child_start}–{child_end}")
    elif total:
        lines.append(f"Current child: {min(placed + 1, total)}")
    lines.extend([
        f"Unknown: {int(info.get('unknown') or 0)}",
        f"Failed: {int(info.get('failed') or 0)}",
        f"Unsubmitted: {int(info.get('unsubmitted') or 0)}",
        f"Status: {status}",
        f"Elapsed: {elapsed}s",
    ])
    backoff = info.get("backoff_seconds")
    if backoff:
        lines.append(f"Backoff: {backoff}s")
    return "\n".join(lines)


async def _dispatch_aftermath_ladder_in_background(
    adapter: Any, query: Any, chat_key: Tuple[Any, ...], suffix: str
) -> None:
    state = _WIZARD._state_for(chat_key)
    if getattr(state, "state", None) == "ladder_submitting" or state.ladder.get("in_flight"):
        await _edit_query_text(query, "⏳ Aftermath ladder already submitting; wait for its result.")
        return
    state.ladder["in_flight"] = True
    initial_count = _int_count(state.ladder.get("order_count"))
    initial_volume = str(
        state.ladder.get("quantized_total_volume")
        or state.ladder.get("total_volume")
        or (state.ladder.get("incomplete") or {}).get("requested_volume")
        or "0"
    )
    initial_symbol = str(state.ladder.get("symbol") or state.symbol or "BTC")
    await _edit_query_text(query, _aftermath_ladder_progress_text({
        "status": "preparing ladder",
        "placed": 0,
        "total": initial_count,
        "confirmed_volume": "0",
        "quantized_total_volume": initial_volume,
        "symbol": initial_symbol,
        "unsubmitted": initial_count,
    }), None)

    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    latest_progress: List[Optional[Dict[str, Any]]] = [None]
    milestones: Deque[Dict[str, Any]] = deque()
    stopping = [False]

    def _store_progress(info: Dict[str, Any]) -> None:
        if info.get("milestone"):
            milestones.append(info)
        else:
            latest_progress[0] = info
        wake.set()

    def on_progress(info: Any) -> None:
        try:
            loop.call_soon_threadsafe(_store_progress, dict(info or {}))
        except Exception:
            pass

    state.ladder["on_progress"] = on_progress

    async def _job() -> None:
        last = 0.0
        pump_task: Optional[asyncio.Task[Any]] = None

        async def _pump() -> None:
            nonlocal last
            while True:
                await wake.wait()
                delay = _CANCEL_PROGRESS_MIN_INTERVAL_S - (time.monotonic() - last)
                if last and delay > 0:
                    await asyncio.sleep(delay)
                if milestones:
                    info = milestones.popleft()
                else:
                    info = latest_progress[0]
                    latest_progress[0] = None
                wake.clear()
                if milestones or latest_progress[0] is not None:
                    wake.set()
                if info is None:
                    if stopping[0]:
                        return
                    continue
                last = time.monotonic()
                await _edit_query_text(query, _aftermath_ladder_progress_text(info))
                if stopping[0] and not milestones and latest_progress[0] is None:
                    return

        pump_task = asyncio.create_task(_pump())
        screen: Optional[Screen] = None
        try:
            screen = await asyncio.to_thread(_WIZARD.handle_callback, chat_key, suffix)
        except Exception:
            logger.exception("trade wizard: background Aftermath ladder failed")
        finally:
            detach = getattr(_WIZARD._desk, 'detach_callback', None)
            if callable(detach): detach(on_progress)
            stopping[0] = True
            wake.set()
            if pump_task is not None:
                await pump_task
            state.ladder.pop("on_progress", None)
            state.ladder["in_flight"] = False
        if screen is None:
            await _edit_query_text(query, "❌ Aftermath ladder failed.")
            return
        from plugins.platforms.telegram.adapter import InlineKeyboardButton, InlineKeyboardMarkup
        rows = []
        for row in screen.buttons:
            button_row = []
            for btn in row:
                if not isinstance(btn, dict):
                    continue
                label = str(btn.get("text", ""))
                suffix_data = str(btn.get("callback_data", ""))
                if not label or not suffix_data:
                    continue
                button_row.append(InlineKeyboardButton(label, callback_data=f"trade:{suffix_data}"))
            if button_row:
                rows.append(button_row)
        keyboard = InlineKeyboardMarkup(rows) if rows else None
        try:
            await query.edit_message_text(text=screen.text, reply_markup=keyboard)
        except Exception:
            query_message = getattr(query, "message", None)
            chat_id = _chat_id_from_message(query_message)
            if chat_id is not None:
                metadata = _metadata_from_message(query_message)
                await _send_screen(adapter, str(chat_id), screen, metadata=metadata)

    asyncio.create_task(_job())


async def _dispatch_cancel_group_in_background(adapter: Any, query: Any, chat_key: Tuple[Any, ...], suffix: str) -> None:
    """Ack + ⏳ immediately; run cancel off the Telegram update path."""
    state = _WIZARD._state_for(chat_key)
    if state.cancel.get("in_flight"):
        await _edit_query_text(query, "⏳ Cancellation already in progress…")
        return
    count = 0
    try:
        count = int(state.cancel.get("order_count") or 0)
    except Exception:
        count = 0
    if not count:
        count = len(list(state.cancel.get("tickets") or []))
    if not count:
        group = _WIZARD._cancel_group_details(chat_key)
        count = int(getattr(group, "order_count", 0) or 0) if group is not None else 0
    state.cancel["order_count"] = count
    state.cancel["in_flight"] = True
    await _edit_query_text(query, _cancel_progress_text(state, total=count), None)

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def on_progress(info: Any) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, dict(info or {}))
        except Exception:
            pass

    state.cancel["on_progress"] = on_progress

    async def _job() -> None:
        last = 0.0
        pump_done = asyncio.Event()

        async def _pump() -> None:
            nonlocal last
            while True:
                info = await queue.get()
                if info is None:
                    pump_done.set()
                    return
                now = time.monotonic()
                done = info.get("done")
                total = info.get("total") or count
                if now - last < _CANCEL_PROGRESS_MIN_INTERVAL_S and done not in (None, total):
                    continue
                last = now
                await _edit_query_text(query, _cancel_progress_text(state, done=done, total=total))

        pump_task = asyncio.create_task(_pump())
        screen: Optional[Screen] = None
        try:
            screen = await asyncio.to_thread(_WIZARD.handle_callback, chat_key, suffix)
        except Exception:
            logger.exception("trade wizard: background cancel failed")
        finally:
            try:
                await queue.put(None)
                await asyncio.wait_for(pump_task, timeout=2)
            except Exception:
                pump_task.cancel()
            detach = getattr(_WIZARD._desk, 'detach_callback', None)
            if callable(detach): detach(on_progress)
            state.cancel["in_flight"] = False
            state.cancel.pop("on_progress", None)
        if screen is None:
            await _edit_query_text(query, "❌ Cancellation failed.")
            return
        from plugins.platforms.telegram.adapter import InlineKeyboardButton, InlineKeyboardMarkup
        rows = []
        for row in screen.buttons:
            button_row = []
            for btn in row:
                if not isinstance(btn, dict):
                    continue
                label = str(btn.get("text", ""))
                suffix_data = str(btn.get("callback_data", ""))
                if not label or not suffix_data:
                    continue
                button_row.append(InlineKeyboardButton(label, callback_data=f"trade:{suffix_data}"))
            if button_row:
                rows.append(button_row)
        keyboard = InlineKeyboardMarkup(rows) if rows else None
        try:
            await query.edit_message_text(text=screen.text, reply_markup=keyboard)
        except Exception:
            query_message = getattr(query, "message", None)
            chat_id = _chat_id_from_message(query_message)
            if chat_id is not None:
                metadata = _metadata_from_message(query_message)
                await _send_screen(adapter, str(chat_id), screen, metadata=metadata)

    asyncio.create_task(_job())


async def handle_trade_callback(adapter: Any, query: Any, data: str) -> None:
    """Handle a ``trade:`` prefixed callback query.

    The adapter has already routed the call here because
    ``data.startswith("trade:")``. This function strips the
    ``trade:`` prefix, runs the wizard one step, edits the
    originating message in place to the next screen, and
    acknowledges the query.

    Long exchange writes (especially large ladders) run in a worker
    thread via ``asyncio.to_thread`` so the gateway event loop stays
    responsive. Blocking the loop causes the shutdown watchdog to exit
    with code 75 mid-submit and leave partial books on the venue.

    On any failure, the query is still acknowledged (so the user
    doesn't see a stuck "loading…" indicator) and the failure
    is logged. The wizard's state is left untouched.
    """
    try:
        # data still carries the "trade:" prefix here — the adapter
        # passes the raw query.data and we strip it ourselves so
        # the contract is explicit at the boundary.
        suffix = data
        if suffix.startswith("trade:"):
            suffix = suffix[len("trade:"):]
        query_message = getattr(query, "message", None)
        from .confirmation import telegram_actor_key
        chat_key = telegram_actor_key(_WIZARD, _chat_key_from_message(query_message), getattr(query, "from_user", None))

        # Ack early so Telegram does not show a stuck spinner while a
        # multi-minute ladder runs off the event loop.
        from .confirmation import route_telegram_preview, display_telegram_preview
        consumed, query = await route_telegram_preview(query, "trade", suffix, _WIZARD, chat_key)
        if consumed:
            return
        try:
            await query.answer()
        except Exception:
            pass

        # Summative Report entry → stream progress immediately instead of
        # blocking on the full snapshot.  Every other suffix uses the
        # standard sync path.
        if _is_summative_entry(suffix):
            await _dispatch_summative_progressively(adapter, query, chat_key, suffix)
            return

        # Aggregate protection confirm → run the job off the update path so
        # the event loop stays responsive (same pattern as the group cancel).
        if suffix.startswith(f"{summative_protection_ui.PROT_PREFIX}:confirm:"):
            try:
                await _dispatch_protection_in_background(adapter, query, chat_key, suffix.rsplit(":", 1)[1])
            except Exception:
                logger.exception("trade wizard: background protection dispatch failed")
            return

        # ladder_confirm + confirm → show progress before the long write.
        if suffix.startswith(("confirm:", "resume_confirm:")):
            try:
                state = _WIZARD._state_for(chat_key)
                current = getattr(state, "state", None)
                if (
                    state.exchange == "aftermath"
                    and suffix.startswith(("confirm:", "resume_confirm:"))
                    and current in {"ladder_confirm", "ladder_resume_confirm"}
                ):
                    await _dispatch_aftermath_ladder_in_background(adapter, query, chat_key, suffix)
                    return
                if current in {"ladder_confirm", "ladder_resume_confirm"}:
                    from plugins.trade.progress_dispatcher import dispatch_ladder_progress  # noqa: PLC0415
                    if await dispatch_ladder_progress(adapter, query, chat_key, suffix, _WIZARD):
                        return
                if suffix.startswith("confirm:") and current == "ladder_confirm":
                    await query.edit_message_text(
                        text=(
                            "⏳ Submitting ladder…\n"
                            "Large books can take 1–3 minutes. "
                            "Keep this chat open; the result will replace this message."
                        ),
                        reply_markup=None,
                    )
                elif suffix.startswith("confirm:") and current == "cancel_group_confirm":
                    await _dispatch_cancel_group_in_background(adapter, query, chat_key, suffix)
                    return
            except Exception:
                pass

        # NEVER call sync desk/exchange I/O on the gateway event-loop
        # thread — watchdog liveness probes will fail (exit 75).
        screen = await asyncio.to_thread(_WIZARD.handle_callback, chat_key, suffix)
        if await display_telegram_preview("trade", screen, _WIZARD, chat_key, query=query):
            return
        # Build the inline keyboard for the new screen.
        from plugins.platforms.telegram.adapter import (
            InlineKeyboardButton,
            InlineKeyboardMarkup,
        )
        rows = []
        for row in screen.buttons:
            button_row = []
            for btn in row:
                if not isinstance(btn, dict):
                    continue
                label = str(btn.get("text", ""))
                suffix_data = str(btn.get("callback_data", ""))
                if not label or not suffix_data:
                    continue
                button_row.append(
                    InlineKeyboardButton(
                        label,
                        callback_data=f"trade:{suffix_data}",
                    )
                )
            if button_row:
                rows.append(button_row)
        keyboard = InlineKeyboardMarkup(rows) if rows else None
        try:
            await query.edit_message_text(
                text=screen.text,
                reply_markup=keyboard,
            )
        except Exception:
            # Edit failed (e.g. message too old). Fall back to a
            # fresh send so the user still sees the next screen.
            chat_id = _chat_id_from_message(query_message)
            if chat_id is not None:
                metadata = _metadata_from_message(query_message)
                await _send_screen(adapter, str(chat_id), screen, metadata=metadata)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "trade wizard: callback dispatch failed: %s", exc, exc_info=True,
        )
        try:
            await query.answer()
        except Exception:
            pass


async def handle_trade_text(adapter: Any, msg: Any) -> bool:
    """Handle free-text input for wizard states that explicitly await it."""
    try:
        from .confirmation import telegram_actor_key
        chat_key = telegram_actor_key(_WIZARD, _chat_key_from_message(msg), getattr(msg, "from_user", None))
        text = getattr(msg, "text", "") or ""
        # Off-loop: free-text steps can still trigger exchange I/O.
        screen = await asyncio.to_thread(_WIZARD.handle_text, chat_key, text)
        if screen is None:
            return False
        from .confirmation import display_telegram_preview
        if await display_telegram_preview("trade", screen, _WIZARD, chat_key, source=msg):
            return True
        chat_id = _chat_id_from_message(msg)
        if chat_id is None:
            logger.warning("trade wizard: cannot determine chat_id for text input")
            return True
        metadata = _metadata_from_message(msg)
        await _send_screen(adapter, str(chat_id), screen, metadata=metadata)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("trade wizard: text dispatch failed: %s", exc, exc_info=True)
        return False


def _chat_id_from_message(msg: Any) -> Optional[str]:
    """Extract a string chat_id from a python-telegram-bot Message."""
    if msg is None:
        return None
    chat = getattr(msg, "chat", None)
    if chat is None:
        return None
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        return None
    return str(chat_id)


async def _send_screen(
    adapter: Any,
    chat_id: str,
    screen: Any,
    *,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """Send a wizard screen via the supplied telegram adapter.

    Uses the adapter's plugin-facing ``send_inline_keyboard`` helper.
    The helper does the transport; the wizard owns the screen
    layout and the ``trade:`` prefix.
    """
    send = getattr(adapter, "send_inline_keyboard", None)
    if not callable(send):
        # Fall back to plain text. The wizard still completes; the
        # user sees the screen text but no buttons. This is a
        # degraded path for adapters that don't yet support plugin
        # inline keyboards.
        fallback = getattr(adapter, "send", None)
        if callable(fallback):
            try:
                await fallback(chat_id, screen.text, metadata=metadata)
            except Exception as send_err:  # noqa: BLE001
                logger.warning("Plain-text fallback send failed: %s", send_err)
        return
    try:
        await send(
            chat_id=chat_id,
            text=screen.text,
            buttons=screen.buttons,
            callback_prefix="trade",
            metadata=metadata,
        )
    except Exception as send_err:  # noqa: BLE001
        logger.warning("send_inline_keyboard failed: %s", send_err)


__all__ = [
    "TradeWizard",
    "Screen",
    "WizardState",
    "BUTTON_BACK",
    "BUTTON_EXIT",
    "BUTTON_REFRESH",
    "handle_trade_command",
    "handle_trade_callback",
    "handle_trade_text",
]
