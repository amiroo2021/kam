"""Confirmation seal for a single user-facing confirm."""
from __future__ import annotations

import hashlib
import json

FIELDS = (
    "operation",
    "exchange",
    "account",
    "symbol",
    "side",
    "ticket",
    "tickets",
    "price",
    "volume",
    "order_type",
    "distribution",
    "order_count",
    "total_volume",
    "start_price",
    "end_price",
    "quantity",
    "size",
    "tp",
    "sl",
    "tp_price",
    "sl_price",
    "children",
    "order_ids",
    "leverage",
    "reduce_only",
    "client_order_id",
    "execution_id",
)


def confirmation_fingerprint(request: dict) -> str:
    body = {key: request.get(key) for key in FIELDS if key in request}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def apply_confirmation(request: dict) -> dict:
    sealed = {key: value for key, value in request.items() if key != "confirmation_fingerprint"}
    sealed["confirmed"] = True
    sealed["confirmation_fingerprint"] = confirmation_fingerprint(sealed)
    return sealed


def bind_preview(holder: dict, fields: dict, *, new: bool = False) -> str:
    """Store the operation id when the confirm preview is created.

    The same preview reuses the id. Changed fields, or new=True, mint another.
    A matching fingerprint is not proof the user confirmed. Only the confirm
    handler may call apply_confirmation, and only a process that can read the
    mode 0600 token can submit that sealed request.
    """
    import uuid
    fingerprint = confirmation_fingerprint(fields)
    if not new and holder.get("operation_id") and holder.get("preview_fingerprint") == fingerprint:
        return str(holder["operation_id"])
    operation_id = uuid.uuid4().hex
    holder["operation_id"] = operation_id
    holder["preview_fingerprint"] = fingerprint
    return operation_id
