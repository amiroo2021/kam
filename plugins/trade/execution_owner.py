"""Fail closed when a backend process owns live writes."""
from __future__ import annotations

import fcntl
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
    path.write_text(
        json.dumps({"owner": "backend", "token": token, "pid": os.getpid()}) + "\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o600)


def acquire_execution(path: Path, token: str) -> None:
    """Take live-write authority. Refuses while a legacy write holds the lock."""
    lock = path.with_name(path.name + ".legacy.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise RuntimeError("legacy execution in progress") from exc
    try:
        write_owner(path, token)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def hold_legacy_execution(owner: Optional[Path]):
    """Serialize a legacy write with ownership acquisition."""
    class _Hold:
        def __enter__(self):
            self.fd = None
            if owner is None:
                return self
            lock = owner.with_name(owner.name + ".legacy.lock")
            lock.parent.mkdir(parents=True, exist_ok=True)
            self.fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
            return self

        def __exit__(self, *args):
            if self.fd is not None:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
                os.close(self.fd)
    return _Hold()


def clear_owner(path: Path) -> None:
    if path.is_file():
        path.unlink()


def write_blocked(request: dict) -> Optional[str]:
    """Return an error code when this process must not perform a live write."""
    owner = load_owner()
    backend_mode = bool(os.environ.get("TRADE_BACKEND_SOCKET", "").strip())
    if owner is None and not backend_mode:
        return None
    if owner is None or owner.get("invalid"):
        return "EXECUTION_OWNER_INVALID"
    pid = owner.get("pid")
    if pid and not _pid_alive(int(pid)):
        return "EXECUTION_OWNER_STALE"
    operation = str(request.get("operation") or "")
    if operation in READ_OPERATIONS:
        return None
    token = str(request.get("execution_owner_token") or "")
    if token and token == owner.get("token"):
        return None
    return "EXECUTION_OWNED"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def strip_owner_token(request: dict) -> dict:
    cleaned = dict(request)
    cleaned.pop("execution_owner_token", None)
    cleaned.pop("confirmed", None)
    cleaned.pop("confirmation_fingerprint", None)
    return cleaned
