"""Identity of a displayed execution preview (not a client authentication MAC)."""
from __future__ import annotations

from copy import deepcopy

import hashlib
import json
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

    label = {"running": "PENDING", "pending": "PENDING", "complete": "COMPLETE",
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
    return receipt_from_row(row, operation_id)


def pending_receipt(response, operation_id):
    data = getattr(response, "data", None) or {}
    state = str(data.get("state") or "").lower()
    if state not in {"pending", "running", "ambiguous", "unknown", "partial"}:
        return None
    return _receipt(state, operation_id, response)


async def follow_displayed_receipt(query, namespace, suffix, client):
    """After a gateway restart, use the bot's original receipt message, never a write button.

    Telegram callback data alone is untrusted. Only read the ID if Telegram also
    supplied this bot's original, non-forwarded message with that exact button
    and ID in its text. No wizard state or second write is reconstructed.
    """
    import asyncio
    import re

    ident = suffix.removeprefix("receipt:")
    msg = getattr(query, "message", None)
    author = getattr(msg, "from_user", None)
    markup = getattr(msg, "reply_markup", None)
    try:
        bot_id = query.get_bot().id
    except (AttributeError, RuntimeError):
        return False
    if (not re.fullmatch(r"(?:[a-f0-9]{16}|[a-f0-9]{32})", ident) or not bot_id or
            not getattr(author, "is_bot", False) or getattr(author, "id", None) != bot_id or
            getattr(msg, "forward_origin", None) or getattr(msg, "forward_date", None) or
            ident not in (getattr(msg, "text", "") or "") or
            not any(getattr(btn, "callback_data", None) == f"{namespace}:{suffix}"
                    for row in (getattr(markup, "inline_keyboard", None) or ()) for btn in row)):
        return False
    receipt = await asyncio.to_thread(read_receipt, client, ident)
    message = (receipt or {}).get("message", f"Status unavailable for {ident}. Do not resubmit.")
    await query.edit_message_text(text=message, reply_markup=markup)
    return True
