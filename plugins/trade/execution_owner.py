"""Fail closed when a backend process owns live writes."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

READ_OPERATIONS = frozenset({
    "balance",
    "positions_orders",
    "positions",
    "open_orders",
    "market_price",
    "resolve_instrument",
    "list_instruments",
    "get_tickers",
    "plan_ladder",
    "preview",
    "portfolio",
    "account_snapshot",
    "ladder_capacity",
    "ladder_reconcile",
    "orders",
    "order_history",
    "preview_order",
    "fills",
    "order_status",
})


def owner_path() -> Optional[Path]:
    raw = os.environ.get("TRADE_EXECUTION_OWNER_FILE", "").strip()
    return Path(raw) if raw else None


def load_owner() -> Optional[dict]:
    path = owner_path()
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"invalid": True}
    if not payload.get("owner") or not payload.get("token"):
        return {"invalid": True}
    return payload


def write_owner(path: Path, token: str) -> None:
    path.write_text(json.dumps({"owner": "backend", "token": token}) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def clear_owner(path: Path) -> None:
    if path.is_file():
        path.unlink()


def write_blocked(request: dict) -> Optional[str]:
    """Return an error code when this process must not perform a live write."""
    owner = load_owner()
    if owner is None:
        return None
    if owner.get("invalid"):
        return "EXECUTION_OWNER_INVALID"
    operation = str(request.get("operation") or "")
    if operation in READ_OPERATIONS:
        return None
    token = str(request.get("execution_owner_token") or "")
    if token and token == owner.get("token"):
        return None
    return "EXECUTION_OWNED"


def strip_owner_token(request: dict) -> dict:
    cleaned = dict(request)
    cleaned.pop("execution_owner_token", None)
    cleaned.pop("confirmed", None)
    return cleaned
