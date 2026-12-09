"""Identity of a displayed execution preview (not a client authentication MAC)."""
from __future__ import annotations

from base64 import urlsafe_b64encode
from copy import deepcopy

import hashlib
import json
import re
import uuid
from decimal import Decimal
from threading import Lock

_LOCK = Lock()
_TRANSPORT = {"on_progress", "confirmed", "confirmation_fingerprint"}


def _json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"unsupported preview value: {type(value).__name__}")


def confirmation_fingerprint(request: dict) -> str:
    body = {k: v for k, v in request.items() if k not in _TRANSPORT}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False, default=_json_value).encode()).hexdigest()


def apply_confirmation(request: dict) -> dict:
    if request.get("desk") not in {"perp", "spot"} or not request.get("operation_id"):
        raise ValueError("confirmed write requires desk and preview operation_id")
    return dict(request, confirmed=True, confirmation_fingerprint=confirmation_fingerprint(request))


def bind_preview(holder, fields, *, desk="perp", client=None, new=False, operation_id=None):
    """Register before rendering. Never replace a receipt from the write path."""
    previous = holder.get("operation_id")
    ident = operation_id or (previous if not new else None) or uuid.uuid4().hex
    request = dict(fields, desk=desk, operation_id=ident)
    fingerprint = confirmation_fingerprint(request)
    if not new and previous == ident and holder.get("preview_fingerprint") == fingerprint:
        return ident
    if not operation_id and previous == ident:
        ident = request["operation_id"] = uuid.uuid4().hex
        fingerprint = confirmation_fingerprint(request)
    register = getattr(client, "register_preview", None)
    if callable(register):
        register({k: v for k, v in request.items() if k not in _TRANSPORT})
    holder.update(operation_id=ident, preview_fingerprint=fingerprint, submitted=False)
    return ident


def claim_preview(holder, fields, operation_id, *, desk):
    """Compare the actual request, then claim once (including legacy local desks)."""
    with _LOCK:
        if not operation_id or operation_id != holder.get("operation_id") or holder.get("submitted"):
            return None
        request = dict(deepcopy({k: v for k, v in fields.items() if k != "on_progress"}),
                       desk=desk, operation_id=operation_id)
        if callable(fields.get("on_progress")):
            request["on_progress"] = fields["on_progress"]
        if confirmation_fingerprint(request) != holder.get("preview_fingerprint"):
            return None
        holder["submitted"] = True
        return apply_confirmation(request)


def _receipt(state, ident, result):
    def get(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    label = {"preview": "NOT_ADMITTED", "running": "PENDING", "pending": "PENDING", "complete": "COMPLETE",
             "partial": "PARTIAL", "rejected": "REJECTED", "reconciled_accepted": "RECONCILED_ACCEPTED",
             "reconciled_rejected": "RECONCILED_REJECTED"}.get(state, "UNKNOWN")
    counts = {}
    for component, accepted, requested in (("ladder", "accepted_child_count", "requested_order_count"),
                                          ("cancel_group", "cancelled_order_count", "targeted_order_count")):
        row = get(result, component)
        if row is not None:
            counts = dict(partial=bool(get(row, "partial")), accepted=get(row, accepted), requested=get(row, requested))
            if counts["partial"] and label in {"COMPLETE", "REJECTED"}:
                label = "PARTIAL"
            break
    progress = ""
    if counts.get("accepted") is not None and counts.get("requested") is not None:
        progress = f" · {counts['accepted']}/{counts['requested']} reported"
    return dict(success=label in {"COMPLETE", "RECONCILED_ACCEPTED"}, status=label, operation_id=ident,
                message=f"{label}: operation {ident}{progress}. Check status; do not resubmit.", **counts)


def receipt_from_row(row, operation_id):
    return _receipt(str(row.get("state") or "unknown"), operation_id, row.get("result"))


def read_receipt(client, operation_id):
    """Read-only status lookup; never turn transport uncertainty into rejection."""
    status = getattr(client, "status", None)
    if not callable(status):
        return None
    try:
        row = status(operation_id)
    except (ConnectionError, TimeoutError, OSError, RuntimeError, ValueError):
        row = {}
    if not isinstance(row, dict) or row.get("ok") is not True or row.get("operation_id") != operation_id:
        row = {}
    return receipt_from_row(row, operation_id)


def pending_receipt(response, operation_id):
    data = getattr(response, "data", None) or {}
    state = str(data.get("state") or "").lower()
    if state not in {"pending", "running", "ambiguous", "unknown", "partial"}:
        return None
    return _receipt(state, operation_id, response)


# Telegram authenticates message authorship and the original reply markup; it
# does NOT vouch for callback_data. Store the context digest in that markup,
# alongside each registered operation ID, not in the exchange request. No
# signing key, frontend database or replayable execution authority is needed.
_WRITE_PREFIXES = ("confirm:", "resume_confirm:", "place:", "cx:", "ladder_confirm:", "sr:prot:confirm:")
_ID = re.compile(r"(?:[a-f0-9]{16}|[a-f0-9]{32})\Z")


def _status_suffix(ns, ident, msg, user):
    actor = getattr(user, "id", None)
    chat = getattr(getattr(msg, "chat", None), "id", None)
    mid = getattr(msg, "message_id", None)
    author = getattr(getattr(msg, "from_user", None), "id", None)
    if not all((actor, chat, mid, author)) or not _ID.fullmatch(ident):
        raise ValueError("Telegram preview requires originating user, chat and message")
    context = [ns, ident, actor, chat, getattr(msg, "message_thread_id", None), mid, author]
    digest = hashlib.sha256(json.dumps(context, separators=(",", ":")).encode()).digest()
    return f"receipt:{ident}:{urlsafe_b64encode(digest[:9]).decode()}"


def telegram_actor_key(wizard, chat_key, user):
    # A group/topic is not a principal. A second actor cannot drive the first
    # actor's draft to a fresh preview by typing or tapping another keyboard.
    if callable(getattr(wizard._desk, "status", None)):
        uid = getattr(user, "id", None)
        if not uid:
            raise ValueError("Telegram user unavailable")
        return (*chat_key, ("user", uid))
    return chat_key


def _write_button(screen):
    return next((b["callback_data"] for row in screen.buttons for b in row
                 if b["callback_data"].startswith(_WRITE_PREFIXES)), None)


def _keyboard(ns, rows):
    from plugins.platforms.telegram.adapter import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton(b["text"], callback_data=f"{ns}:{b['callback_data']}")
                                 for b in row] for row in rows])


async def display_telegram_preview(ns, screen, wizard, chat_key, *, query=None, source=None):
    """Registering happened at render. Only now publish a message-bound keyboard."""
    confirm = _write_button(screen)
    if not confirm or not callable(getattr(wizard._desk, "status", None)):
        return False
    if query is None:
        # A new send has no message ID yet. The reservation is inert even if
        # the frontend dies here. The first actionable edit contains both keys.
        msg = await source.reply_text("Preparing confirmation…")
        user, edit = source.from_user, msg.edit_text
    else:
        msg, user, edit = query.message, query.from_user, query.edit_message_text
    children = [b["callback_data"].split(":")[1] for row in screen.buttons for b in row
                if b["callback_data"].startswith("receipt:")]
    if confirm.startswith("sr:prot:confirm:") and not children:
        raise ValueError("missing protection child receipts")
    ids = children or [confirm.rsplit(":", 1)[1]]
    rows = [[b for b in row if not b["callback_data"].startswith("receipt:")] for row in screen.buttons]
    rows = [row for row in rows if row]
    rows[1:1] = [[dict(text="Check status" if len(ids) == 1 else f"Check child {i} status",
                       callback_data=_status_suffix(ns, ident, msg, user))] for i, ident in enumerate(ids, 1)]
    if sum(map(len, rows)) > 100:
        await edit(text="Too many child receipts for one Telegram preview. Select fewer targets.", reply_markup=None)
        return True
    state = wizard._state_for(chat_key)
    state.telegram_confirm = confirm
    await edit(text=screen.text, reply_markup=_keyboard(ns, rows))
    return True


class _ReceiptQuery:
    """Keep the original read actions on every progress/result edit by this worker."""
    def __init__(self, query, ns, buttons):
        self._query, self._prefix, self._buttons = query, ns + ":receipt:", buttons

    def __getattr__(self, key):
        return getattr(self._query, key)

    async def edit_message_text(self, **kwargs):
        from plugins.platforms.telegram.adapter import InlineKeyboardMarkup
        markup = kwargs.get("reply_markup")
        rows = [[b for b in row if not (b.callback_data or "").startswith(self._prefix)]
                for row in getattr(markup, "inline_keyboard", ())]
        kwargs["reply_markup"] = InlineKeyboardMarkup([row for row in rows if row] + [[b] for b in self._buttons])
        return await self._query.edit_message_text(**kwargs)


async def route_telegram_preview(query, ns, suffix, wizard, chat_key):
    """Return (consumed, query). Recovery can only observe; never rebuild a wizard."""
    import asyncio
    is_status = suffix.startswith("receipt:")
    is_write = suffix.startswith(_WRITE_PREFIXES) or suffix + ":" in _WRITE_PREFIXES
    msg = getattr(query, "message", None)
    buttons = [b for row in getattr(getattr(msg, "reply_markup", None), "inline_keyboard", ()) for b in row]
    receipt_prefix = ns + ":receipt:"
    receipts = [b for b in buttons if (b.callback_data or "").startswith(("trade:receipt:", "tradespot:receipt:"))]
    state = wizard._states.get(chat_key)
    if not receipts and not is_status and not is_write:
        if state is not None:
            state.telegram_confirm = None
        return False, query
    if not receipts and not is_status and not callable(getattr(wizard._desk, "status", None)):
        return False, query  # legacy local execution, no backend receipts
    try:
        author = msg.from_user
        if (not author.is_bot or author.id != query.get_bot().id or getattr(msg, "forward_origin", None)
                or getattr(msg, "forward_date", None) or not receipts
                or not any(b.callback_data == f"{ns}:{suffix}" for b in buttons)):
            raise ValueError
        ids = []
        for b in receipts:
            ident = b.callback_data[len(receipt_prefix):].split(":")[0]
            if b.callback_data != ns + ":" + _status_suffix(ns, ident, msg, query.from_user):
                raise ValueError
            ids.append(ident)
    except (ValueError, AttributeError, RuntimeError):
        await query.answer(text="Not your original trading preview.", show_alert=True)
        return True, query
    if not is_status and not is_write:
        if state is not None:
            state.telegram_confirm = None
        return False, query
    if not is_status:
        if state and getattr(state, "telegram_confirm", None) == suffix:
            state.telegram_confirm = None  # never restore or replay this capability
            return False, _ReceiptQuery(query, ns, receipts)
        if len(ids) > 1:
            await query.answer(text="Preview no longer active. Check each child status.", show_alert=True)
            return True, query
    ident = suffix.split(":")[1] if is_status else ids[0]
    row = await asyncio.to_thread(read_receipt, wizard._desk, ident)
    await query.answer(text=(row or {}).get("message", "Status unavailable. Do not resubmit.")[:200], show_alert=True)
    return True, query
