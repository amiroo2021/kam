"""One local process that owns TradeDesk and SpotDesk.

A second process cannot take the lock. A repeated operation id is not
executed again. A dropped client does not cancel the work.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
from pathlib import Path
from typing import Any, Optional

import fcntl

from plugins.trade.canonical_codec import response_from_dict as _response_from_dict


def _fingerprint(request: dict) -> str:
    body = {key: value for key, value in request.items() if key not in {"on_progress", "execution_owner_token", "confirmed"}}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


class TradeBackend:
    def __init__(self, perp: Any, root: Path, spot: Any = None) -> None:
        self.perp = perp
        self.spot = spot
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.socket_path = self.root / "trade.sock"
        self.token_path = self.root / "token"
        self.journal_path = self.root / "operations.jsonl"
        self.lock_path = self.root / "owner.lock"
        self._lock_fd: Optional[int] = None
        self._stop = threading.Event()
        self._drain = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ops_lock = threading.Lock()
        self._ops: dict[str, dict] = {}
        self._token = os.urandom(16).hex()
        self._load_journal()

    def start(self) -> None:
        self._acquire_lock()
        if self.socket_path.exists():
            self.socket_path.unlink()
        self.token_path.write_text(self._token, encoding="utf-8")
        os.chmod(self.token_path, 0o600)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        server.listen(16)
        server.settimeout(0.2)
        self._server = server
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def acquire_execution(self) -> None:
        """Take live-write authority. A read-only start does not call this."""
        from plugins.trade.execution_owner import acquire_execution, owner_path
        path = owner_path()
        if path is None:
            raise RuntimeError("TRADE_EXECUTION_OWNER_FILE is not set")
        acquire_execution(path, self._token)
        self._owner_path = path

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        server = getattr(self, "_server", None)
        if server is not None:
            server.close()
        if self.socket_path.exists():
            self.socket_path.unlink()
        self._release_lock()

    def drain(self) -> None:
        self._drain.set()

    def active_or_ambiguous(self) -> list[str]:
        with self._ops_lock:
            return [op for op, row in self._ops.items() if row.get("state") in {"running", "ambiguous"}]

    def _acquire_lock(self) -> None:
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise RuntimeError("another backend owns execution") from exc
        self._lock_fd = fd

    def _release_lock(self) -> None:
        if self._lock_fd is None:
            return
        fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        os.close(self._lock_fd)
        self._lock_fd = None

    def _load_journal(self) -> None:
        if not self.journal_path.is_file():
            return
        for index, line in enumerate(self.journal_path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                row = {"operation_id": f"corrupt-{index}", "state": "ambiguous"}
            if row.get("state") == "running":
                row["state"] = "ambiguous"
            self._ops[row["operation_id"]] = row

    def _write(self, row: dict) -> None:
        stored = {key: value for key, value in row.items() if key != "on_progress"}
        self._ops[stored["operation_id"]] = stored
        with self.journal_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(stored, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            raw = b""
            while b"\n" not in raw:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                raw += chunk
            message = json.loads(raw.split(b"\n", 1)[0].decode())
            if message.get("token") != self._token:
                conn.sendall(b'{"ok":false,"error":"unauthorized"}\n')
                return
            method = message.get("method")
            if method == "health":
                body = {"ok": True, "ready": not self._drain.is_set(), "draining": self._drain.is_set()}
            elif method == "status":
                body = self._status(str(message.get("operation_id") or ""))
            elif method == "execute":
                body = self._execute(message)
            elif method == "call":
                body = self._call(message)
            else:
                body = {"ok": False, "error": "unknown method"}
            conn.sendall((json.dumps(body) + "\n").encode())
        except Exception:
            return
        finally:
            conn.close()

    def _status(self, operation_id: str) -> dict:
        with self._ops_lock:
            row = self._ops.get(operation_id)
        if row is None:
            return {"ok": False, "error": "unknown operation", "operation_id": operation_id}
        return {"ok": True, **row}

    def _call(self, message: dict) -> dict:
        desk_name = message.get("desk") or "perp"
        desk = self.spot if desk_name == "spot" else self.perp
        name = str(message.get("name") or "")
        if name.startswith("_") or name in {"execute"}:
            return {"ok": False, "error": "method not exposed"}
        fn = getattr(desk, name, None)
        if not callable(fn):
            return {"ok": False, "error": "unknown method"}
        result = fn(*(message.get("args") or []), **(message.get("kwargs") or {}))
        if hasattr(result, "to_dict"):
            result = result.to_dict()
        return {"ok": True, "result": result}

    def _execute(self, message: dict) -> dict:
        operation_id = str(message.get("operation_id") or "")
        if not operation_id:
            return {"ok": False, "error": "operation_id required"}
        if self._drain.is_set():
            return {"ok": False, "error": "draining", "operation_id": operation_id}
        request = dict(message.get("request") or {})
        request.pop("operation_id", None)
        from plugins.trade.execution_owner import READ_OPERATIONS
        operation = str(request.get("operation") or "")
        if operation not in READ_OPERATIONS and not message.get("confirmed"):
            return {"ok": False, "error": "confirmation required", "operation_id": operation_id}
        if operation not in READ_OPERATIONS:
            from plugins.trade.confirmation import confirmation_fingerprint
            if request.get("confirmation_fingerprint") != confirmation_fingerprint(request):
                return {"ok": False, "error": "confirmation mismatch", "operation_id": operation_id}
        fingerprint = _fingerprint(request)
        with self._ops_lock:
            existing = self._ops.get(operation_id)
            if existing is not None:
                if existing.get("fingerprint") and existing["fingerprint"] != fingerprint:
                    return {"ok": False, "error": "operation payload conflict", "operation_id": operation_id}
                return {"ok": True, **existing}
            row = {
                "operation_id": operation_id,
                "state": "running",
                "fingerprint": fingerprint,
                "events": [{"kind": "started", "operation": operation}],
            }
            self._write(row)
        desk_name = message.get("desk") or "perp"
        desk = self.spot if desk_name == "spot" else self.perp
        request["execution_owner_token"] = self._token
        request["on_progress"] = lambda info, op=operation_id: self._append_progress(op, info)
        try:
            result = desk.execute(request)
            payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
            events = list(self._ops[operation_id].get("events") or []) + [{"kind": "complete"}]
            finished = {"operation_id": operation_id, "state": "complete", "fingerprint": fingerprint, "result": payload, "events": events}
        except Exception as exc:
            finished = {
                "operation_id": operation_id,
                "state": "ambiguous",
                "fingerprint": fingerprint,
                "error": type(exc).__name__,
                "events": list(self._ops[operation_id].get("events") or []),
            }
        with self._ops_lock:
            self._write(finished)
        return {"ok": True, **finished}

    def _append_progress(self, operation_id: str, info) -> None:
        event = dict(info) if isinstance(info, dict) else {"detail": str(info)}
        event.setdefault("kind", "progress")
        with self._ops_lock:
            row = dict(self._ops.get(operation_id) or {"operation_id": operation_id, "state": "running"})
            events = list(row.get("events") or [])
            events.append(event)
            row["events"] = events
            self._ops[operation_id] = row
            self._write(row)


def release_ownership(root: Path) -> None:
    """Refuse to drop the lock while work is unfinished."""
    journal = Path(root) / "operations.jsonl"
    if not journal.is_file():
        return
    latest = {}
    for line in journal.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError("ownership transfer blocked: unfinished operations") from exc
        latest[row.get("operation_id") or f"line-{len(latest)}"] = row
    for row in latest.values():
        if row.get("state") in {"running", "ambiguous"}:
            raise RuntimeError("ownership transfer blocked: unfinished operations")


def reconcile_operation(root: Path, operation_id: str, verifier=None) -> dict:
    """Read-only resolution. Never resubmits."""
    journal = Path(root) / "operations.jsonl"
    last = None
    if journal.is_file():
        for line in journal.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("operation_id") == operation_id:
                last = row
    if last is None:
        return {"operation_id": operation_id, "state": "unknown", "resubmitted": False}
    if last.get("state") != "ambiguous":
        return {"action": "unchanged", "resubmitted": False, **last}
    outcome = verifier(last) if verifier is not None else None
    if outcome in {"accepted", "rejected"}:
        resolved = dict(last)
        resolved["state"] = f"reconciled_{outcome}"
        resolved["resubmitted"] = False
        with journal.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(resolved, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return resolved
    return {
        "action": "needs_operator",
        "resubmitted": False,
        "procedure": (
            "Query the exchange with the stored operation id. Do not resubmit. "
            "Record accepted or rejected only after that read. If the venue cannot say, leave the operation ambiguous."
        ),
        **last,
    }


def transfer_to_legacy(root: Path, owner_file: Path) -> None:
    release_ownership(root)
    from plugins.trade.execution_owner import clear_owner
    clear_owner(owner_file)
