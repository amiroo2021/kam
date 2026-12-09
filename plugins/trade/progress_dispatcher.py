"""Shared background progress dispatcher for exchange ladder placement.

Generalised from ``_dispatch_aftermath_ladder_in_background`` in wizard.py.

The dispatcher is exchange‑agnostic — it reads the agent module's
capability flags (``AGENT_LADDER_PROGRESS_MODE`` / ``AGENT_LADDER_VERIFY_MODE``)
at dispatch time to decide the submission mode and volume label. The
exchange‑specific emit sites live in the agent modules; the dispatcher
only consumes the callback output.

BACKWARD COMPATIBILITY: ``_dispatch_aftermath_ladder_in_background`` is
preserved identically when the wizard wires in this module. Agents without
capability flags keep the static "⏳ Submitting ladder…" message.

SETUP (wire this once in the wizard's callback handler, below the existing
Aftermath guard):

    from plugins.trade.progress_dispatcher import dispatch_ladder_progress

    if suffix in {"confirm", "resume"}:
        try:
            state = _WIZARD._state_for(chat_key)
            current = getattr(state, "state", None)
            if current in {"ladder_confirm", "ladder_result",
                           "ladder_inspect", "action"}:
                if await dispatch_ladder_progress(
                    adapter, query, chat_key, suffix, _WIZARD,
                ):
                    return
        except Exception:
            pass

The dispatcher returns ``True`` when it handled the request (live progress
pump was started), ``False`` when it fell through to the static path.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from plugins.trade.progress_contract import progress_payload, volume_label
from plugins.trade.progress_formatter import ladder_progress_text

logger = logging.getLogger("trade.wizard.progress")

# Telegram message‑edit throttle (seconds). Must be ≥ 1.0 to avoid
# hitting Telegram API rate limits. Mirrors the existing
# _CANCEL_PROGRESS_MIN_INTERVAL_S from wizard.py.
_EDIT_MIN_INTERVAL_S = 1.5


async def dispatch_ladder_progress(
    adapter: Any,
    query: Any,
    chat_key: Tuple[Any, ...],
    suffix: str,
    wizard: Any,
) -> bool:
    """Attempt to show live ladder progress via the shared pump.

    Returns ``True`` if the request was handled (a background task was
    launched), ``False`` if no progress capability was found — the caller
    should proceed with the static message or the generic sync path.

    The ``wizard`` parameter must expose:

        * ``wizard._state_for(chat_key) → state``
        * ``wizard.handle_callback(chat_key, suffix) → Screen``   (blocking;
          run via ``asyncio.to_thread``)
        * ``wizard._desk`` — the TradeDesk singleton (to reach agent modules)
    """
    state = wizard._state_for(chat_key)
    exchange = str(getattr(state, "exchange", "") or "")

    # ── 1. guard: already submitting ──
    if getattr(state, "state", None) == "ladder_submitting" or state.ladder.get(
        "in_flight"
    ):
        try:
            await query.edit_message_text(
                text="⏳ Ladder already submitting; wait for its result."
            )
        except Exception:
            pass
        return True

    # ── 2. read capability from agent module ──
    mode, verify_mode = _read_capability(wizard, exchange)
    if mode is None:
        return False  # caller shows static message

    # ── 3. mark in‑flight ──
    state.ladder["in_flight"] = True

    # load friend‑local helpers once to keep the closure light
    from plugins.platforms.telegram.adapter import (  # noqa: PLC0415
        InlineKeyboardButton,
        InlineKeyboardMarkup,
    )

    async def _edit_query_text(q: Any, text: str, keyboard: Any = None) -> None:
        try:
            await q.edit_message_text(text=text, reply_markup=keyboard)
        except Exception:
            pass

    # ── 4. initial frame ──
    initial_count = _int_count(state.ladder.get("order_count"))
    initial_volume = str(
        state.ladder.get("quantized_total_volume")
        or state.ladder.get("total_volume")
        or (state.ladder.get("incomplete") or {}).get("requested_volume")
        or "0"
    )
    initial_symbol = str(state.ladder.get("symbol") or state.symbol or "BTC")

    vmode = verify_mode or "ack"
    initial_payload = progress_payload(
        status="preparing ladder",
        placed=0,
        total=initial_count,
        unsubmitted=initial_count,
        symbol=initial_symbol,
        target_volume=initial_volume,
        submission_mode=mode,
        confirm_label=volume_label(vmode),
    )
    # Do not await Telegram before the ladder job is scheduled. A slow or
    # failing edit must not delay the first exchange submission.
    asyncio.create_task(
        _edit_query_text(query, ladder_progress_text(initial_payload), None)
    )

    # ── 5. shared pump machinery (identical to Aftermath) ──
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
                delay = _EDIT_MIN_INTERVAL_S - (time.monotonic() - last)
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
                await _edit_query_text(query, ladder_progress_text(info))
                if stopping[0] and not milestones and latest_progress[0] is None:
                    return

        pump_task = asyncio.create_task(_pump())
        screen = None
        try:
            screen = await asyncio.to_thread(wizard.handle_callback, chat_key, suffix)
        except Exception:
            logger.exception(
                "trade wizard: background ladder failed (exchange=%s)", exchange
            )
        finally:
            stopping[0] = True
            wake.set()
            if pump_task is not None:
                await pump_task
            state.ladder.pop("on_progress", None)
            state.ladder["in_flight"] = False
        if screen is None:
            await _edit_query_text(query, "❌ Ladder failed.")
            return
        # Render the final result screen identically to the sync path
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
                        label, callback_data=f"trade:{suffix_data}"
                    )
                )
            if button_row:
                rows.append(button_row)
        keyboard = InlineKeyboardMarkup(rows) if rows else None
        try:
            await query.edit_message_text(text=screen.text, reply_markup=keyboard)
        except Exception:
            query_message = getattr(query, "message", None)
            if query_message is not None:
                from plugins.trade.wizard import (  # noqa: PLC0415
                    _chat_id_from_message,
                    _metadata_from_message,
                    _send_screen,
                )
                chat_id = _chat_id_from_message(query_message)
                if chat_id is not None:
                    metadata = _metadata_from_message(query_message)
                    await _send_screen(adapter, str(chat_id), screen, metadata=metadata)

    asyncio.create_task(_job())
    return True


# ── helpers ─────────────────────────────────────────────────────────────────


def _int_count(v: Any) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def _read_capability(
    wizard: Any, exchange: str
) -> Tuple[Optional[str], Optional[str]]:
    """Read AGENT_LADDER_PROGRESS_MODE and AGENT_LADDER_VERIFY_MODE from
    the agent module identified by ``exchange``.

    Returns (mode: str | None, verify_mode: str | None). Both None means
    "not supported — fall back to static message."
    """
    desk = getattr(wizard, "_desk", None)
    if desk is None:
        return None, None
    # Both desks load agents lazily; the registry is empty until loaded.
    ensure = getattr(desk, "_ensure_loaded", None)
    if callable(ensure):
        try:
            ensure()
        except Exception:  # noqa: BLE001 - fall back to the static message
            return None, None
    registry = getattr(desk, "_agents", None) or {}
    entry = registry.get(exchange)
    if entry is None:
        return None, None
    # Production desks store the loaded agent MODULE directly; wrapper objects
    # (``_agent_module`` / ``module``) are also accepted.
    if hasattr(entry, "AGENT_LADDER_PROGRESS_MODE") or hasattr(entry, "capabilities"):
        mod = entry
    else:
        mod = getattr(entry, "_agent_module", None) or getattr(entry, "module", None)
    if mod is None:
        return None, None
    mode = getattr(mod, "AGENT_LADDER_PROGRESS_MODE", None)
    if not mode or mode == "none":
        return None, None
    # Only agents that actually register the ``ladder`` capability can emit
    # ladder progress; a stale mode flag on a non-ladder agent must not
    # activate the pump.
    cap_fn = getattr(mod, "capabilities", None)
    try:
        caps = [str(c) for c in (cap_fn() if callable(cap_fn) else [])]
    except Exception:  # noqa: BLE001
        return None, None
    if "ladder" not in caps:
        return None, None
    verify = getattr(mod, "AGENT_LADDER_VERIFY_MODE", "ack")
    return str(mode), str(verify)