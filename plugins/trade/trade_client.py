"""Frontend-facing trade client.

The default implementation calls the in-process desk. A socket client is
added beside it. Neither path is installed in production by this module.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional


class InProcessTradeClient:
    """Delegate to the existing desks. Does not add a second engine."""

    def __init__(self, perp: Any, spot: Any = None) -> None:
        self.perp = perp
        self.spot = spot

    def __getattr__(self, name: str):
        return getattr(self.perp, name)

    def list_exchanges(self, desk: str = "perp"):
        return self._desk(desk).list_exchanges()

    def list_accounts(self, exchange: str, desk: str = "perp"):
        return self._desk(desk).list_accounts(exchange)

    def capabilities(self, exchange: str, desk: str = "perp"):
        return self._desk(desk).capabilities(exchange)

    def ladder_max_orders_per_instrument(self, exchange: str, desk: str = "perp"):
        return self._desk(desk).ladder_max_orders_per_instrument(exchange)

    def plan_ladder(self, request: dict, desk: str = "spot"):
        return self._desk(desk).plan_ladder(request)

    def execute(self, request: dict, desk: str = "perp"):
        return self._desk(desk).execute(request)

    def _desk(self, desk: str):
        if desk == "spot":
            if self.spot is None:
                raise RuntimeError("spot desk is not configured")
            return self.spot
        return self.perp


class SocketTradeClient:
    """Talk to the one backend. A dropped call queries the operation id."""

    def __init__(self, socket_path, token_path, timeout_s: float = 2) -> None:
        self.socket_path = str(socket_path)
        self.token_path = Path(token_path)
        self.timeout_s = timeout_s

    @property
    def token(self) -> str:
        return self.token_path.read_text(encoding="utf-8").strip()

    def execute(self, request: dict, desk: str = "perp"):
        operation_id = str(request.get("operation_id") or "")
        if not operation_id:
            import uuid
            operation_id = uuid.uuid4().hex
            request = dict(request)
            request["operation_id"] = operation_id
        callback = request.get("on_progress")
        body = {
            "token": self.token,
            "method": "execute",
            "desk": desk,
            "operation_id": operation_id,
            "confirmed": bool(request.get("confirmed")),
            "request": {k: v for k, v in request.items() if k not in {"operation_id", "confirmed", "on_progress"}},
        }
        poller = self._start_progress_poll(operation_id, callback)
        try:
            reply = self._roundtrip(body)
        except (TimeoutError, ConnectionError, OSError):
            if not operation_id:
                raise
            reply = self.status(operation_id)
        finally:
            self._stop_progress_poll(poller, callback, operation_id)
        if not reply.get("ok") and reply.get("error"):
            raise RuntimeError(reply["error"])
        result = reply.get("result")
        if result is None:
            from plugins.trade.canonical import CanonicalResponse
            return CanonicalResponse(
                success=False,
                operation=str(request.get("operation") or ""),
                exchange=str(request.get("exchange") or ""),
                account=str(request.get("account") or ""),
                data={"state": reply.get("state"), "operation_id": operation_id},
            )
        from plugins.trade.trade_backend import _response_from_dict
        return _response_from_dict(result)

    def _start_progress_poll(self, operation_id: str, callback):
        if not operation_id or not callable(callback):
            return None
        import threading
        import time
        stop = threading.Event()
        seen = {"n": 0}

        def poll() -> None:
            while not stop.is_set():
                try:
                    row = self.status(operation_id)
                except Exception:
                    time.sleep(0.02)
                    continue
                self._emit_new(callback, row.get("events") or [], seen)
                if row.get("state") in {"complete", "ambiguous"}:
                    return
                time.sleep(0.02)

        thread = threading.Thread(target=poll, daemon=True)
        thread.start()
        return stop, thread, seen

    def _stop_progress_poll(self, poller, callback, operation_id: str) -> None:
        if poller is None:
            return
        stop, thread, seen = poller
        stop.set()
        thread.join(timeout=0.5)
        if not callable(callback):
            return
        try:
            row = self.status(operation_id)
        except Exception:
            return
        self._emit_new(callback, row.get("events") or [], seen)

    @staticmethod
    def _emit_new(callback, events, seen) -> None:
        for event in events[seen["n"]:]:
            if event.get("kind") in {"progress", "milestone"} or event.get("milestone") or event.get("phase"):
                callback(event)
        seen["n"] = len(events)

    def status(self, operation_id: str) -> dict:
        return self._roundtrip({"token": self.token, "method": "status", "operation_id": operation_id})

    def call(self, name: str, *args, desk: str = "perp", **kwargs):
        reply = self._roundtrip({
            "token": self.token,
            "method": "call",
            "desk": desk,
            "name": name,
            "args": list(args),
            "kwargs": kwargs,
        })
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error") or "call failed")
        return reply.get("result")

    def list_exchanges(self, desk: str = "perp"):
        return self.call("list_exchanges", desk=desk)

    def list_accounts(self, exchange: str, desk: str = "perp"):
        return self.call("list_accounts", exchange, desk=desk)

    def capabilities(self, exchange: str, desk: str = "perp"):
        return self.call("capabilities", exchange, desk=desk)

    def health(self) -> dict:
        reply = self._roundtrip({"token": self.token, "method": "health"})
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error") or "health failed")
        return reply

    def _roundtrip(self, body: dict) -> dict:
        import json
        import socket
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(self.timeout_s)
        conn.connect(self.socket_path)
        conn.sendall((json.dumps(body) + "\n").encode())
        raw = b""
        while b"\n" not in raw:
            chunk = conn.recv(65536)
            if not chunk:
                break
            raw += chunk
        conn.close()
        if not raw:
            raise ConnectionError("empty reply")
        return json.loads(raw.split(b"\n", 1)[0].decode())


def frontend_client(name: str, perp, spot=None):
    """One client per frontend. Default is the shared in-process desk."""
    import os
    socket_path = os.environ.get("TRADE_BACKEND_SOCKET", "").strip()
    if not socket_path:
        return perp
    token_path = os.environ.get("TRADE_BACKEND_TOKEN", "")
    if not token_path:
        raise RuntimeError(f"{name} backend socket is set but no token path is configured")
    return SocketTradeClient(socket_path, token_path)


