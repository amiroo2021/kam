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
)


def confirmation_fingerprint(request: dict) -> str:
    body = {key: request.get(key) for key in FIELDS if key in request}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def apply_confirmation(request: dict) -> dict:
    sealed = {key: value for key, value in request.items() if key != "confirmation_fingerprint"}
    sealed["confirmed"] = True
    sealed["confirmation_fingerprint"] = confirmation_fingerprint(sealed)
    return sealed
