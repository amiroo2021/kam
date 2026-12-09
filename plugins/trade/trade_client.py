"""Frontend-facing trade client.

The default implementation calls the in-process desk. A socket client is
added beside it. Neither path is installed in production by this module.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


class InProcessTradeClient:
    """Delegate to the existing desks. Does not add a second engine."""

    def __init__(self, perp: Any, spot: Any = None, *, desk="perp") -> None:
        if desk not in ("perp", "spot") or (desk == "spot" and spot is None):
            raise ValueError("unknown or unavailable desk")
        self.desk = desk
        self._bound = spot if desk == "spot" else perp

    def list_exchanges(self):
        return self._bound.list_exchanges()

    def list_accounts(self, exchange):
        return self._bound.list_accounts(exchange)

    def capabilities(self, exchange):
        return self._bound.capabilities(exchange)

    def ladder_max_orders_per_instrument(self, exchange):
        return self._bound.ladder_max_orders_per_instrument(exchange)

    def plan_ladder(self, request):
        return self._bound.plan_ladder(request)

    def execute(self, request):
        if request.get("desk", self.desk) != self.desk:
            raise RuntimeError("request desk does not match client")
        return self._bound.execute(request)


class SocketTradeClient:
    """Talk to the one backend. A dropped call queries the operation id."""

    def __init__(self, socket_path, token_path, timeout_s: float = 2, *, desk="perp") -> None:
        if desk not in ("perp", "spot"):
            raise ValueError("unknown desk")
        self.desk = desk
        self.socket_path = str(socket_path)
        self.token_path = Path(token_path)
        self.timeout_s = timeout_s
        import threading
        self._subscription_lock = threading.Lock()
        self._subscriptions = {}

    @property
    def token(self) -> str:
        return self.token_path.read_text(encoding="utf-8").strip()

    def register_preview(self, request: dict):
        operation_id = request.get("operation_id")
        if not operation_id or request.get("desk") != self.desk:
            raise RuntimeError("preview operation_id and matching desk required")
        reply = self._roundtrip({"token": self.token, "method": "register_preview", "desk": self.desk,
                                 "operation_id": operation_id, "request": request})
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error") or "preview registration failed")
        return operation_id

    def execute(self, request: dict):
        import uuid
        import time
        from .execution_owner import READ_OPERATIONS
        from .trade_rpc import response_from_wire
        from .canonical import CanonicalResponse

        write = request.get("operation") not in READ_OPERATIONS
        operation_id = request.get("operation_id")
        if write and not operation_id:
            raise RuntimeError("write requires a preexisting preview operation_id")
        if (write or "desk" in request) and request.get("desk") != self.desk:
            raise RuntimeError("request desk does not match client")
        operation_id = operation_id or uuid.uuid4().hex
        callback = request.get("on_progress")
        body = {"token": self.token, "method": "execute", "desk": self.desk,
                "operation_id": operation_id, "confirmed": request.get("confirmed", False),
                "request": {k: v for k, v in request.items() if k != "on_progress"}}
        from .confirmation import confirmation_fingerprint
        expected = confirmation_fingerprint(dict(body["request"], desk=self.desk, operation_id=operation_id))
        poller = self._start_progress_poll(operation_id, callback, expected)
        reply = {}
        try:
            try:
                reply = self._roundtrip(body)
            except (OSError, ValueError):
                # The submit may have reached the backend. Only read its receipt.
                reply = self._recover_status(operation_id, expected)
            if callable(callback):
                while reply.get("state") == "running" and not poller[0].is_set():
                    time.sleep(0.1)
                    reply = self._recover_status(operation_id, expected)
        finally:
            if not reply.get("ok") or reply.get("state") not in {"running","pending","ambiguous","unknown"}:
                self._stop_progress_poll(poller, callback, operation_id, expected)
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error") or "backend rejected request")
        state = reply.get("state")
        if state not in {"ambiguous", "running", "unknown", "pending", "partial"} and reply.get("result") is not None:
            return response_from_wire(reply["result"])
        result = (response_from_wire(reply["result"]) if reply.get("result") is not None else
                  CanonicalResponse(False, str(request.get("operation") or ""),
                                    str(request.get("exchange") or ""), str(request.get("account") or "")))
        from dataclasses import replace
        return replace(result, success=False, data=dict(result.data or {}, state=state or "unknown", operation_id=operation_id))

    def _recover_status(self, operation_id, expected):
        try:
            row = self.status(operation_id)
            if row.get("ok") and row.get("fingerprint") != expected:
                raise RuntimeError("operation payload conflict")
            if row.get("ok") and row.get("state") != "preview":
                return row
        except (OSError, ValueError):
            pass
        return {"ok": True, "state": "unknown", "operation_id": operation_id}

    def _detach(self, operation_id=None, callback=None):
        with self._subscription_lock:
            selected = []
            for ident, listeners in list(self._subscriptions.items()):
                if operation_id is not None and ident != operation_id: continue
                for stop, record in list(listeners.items()):
                    if callback is not None and record[0] is not callback: continue
                    selected.append((stop, *record[1:])); del listeners[stop]
                if not listeners: self._subscriptions.pop(ident, None)
        for stop, detached, gate in selected:
            with gate:
                detached.set(); stop.set()
        return len(selected)

    def detach_progress(self, operation_id):
        return self._detach(operation_id=operation_id)

    def detach_callback(self, callback):
        """Drop one display pump's listeners without detaching other subscribers."""
        return self._detach(callback=callback)

    def _start_progress_poll(self, operation_id: str, callback, expected):
        if not operation_id or not callable(callback): return None
        import threading
        stop = threading.Event(); detached=threading.Event(); gate=threading.RLock()
        seen={"n":0}
        def emit(row):
            with gate:
                if not detached.is_set() and row.get('fingerprint') == expected:
                    self._emit_new(callback,row.get('events') or [],seen,row.get('event_offset',0))
        with self._subscription_lock:
            self._subscriptions.setdefault(operation_id, {})[stop]=(callback,detached,gate)
        def poll():
            try:
                while not stop.is_set():
                    try: row=self.status(operation_id)
                    except Exception:
                        stop.wait(.25); continue
                    emit(row)
                    if row.get('state') not in {None,'preview','running','pending','ambiguous'}: return
                    stop.wait(.02 if row.get('state')=='running' else .25)
            finally:
                with self._subscription_lock:
                    listeners=self._subscriptions.get(operation_id)
                    if listeners is not None:
                        listeners.pop(stop,None)
                        if not listeners: self._subscriptions.pop(operation_id,None)
        thread=threading.Thread(target=poll,daemon=True); thread.start()
        return stop,thread,emit

    def _stop_progress_poll(self, poller, callback, operation_id, expected):
        if poller is None: return
        stop,thread,emit=poller
        stop.set();thread.join(timeout=.5)
        if thread.is_alive(): return
        try: row=self.status(operation_id)
        except Exception: return
        emit(row)  # the same guarded delivery path: explicit detach suppresses final flush

    @staticmethod
    def _emit_new(callback, events, seen, offset=0) -> None:
        for event in events[max(0, seen["n"]-offset):]:
            if event.get("kind") in {"progress", "milestone"} or event.get("milestone") or event.get("phase"):
                try:
                    callback(event)
                except Exception:
                    pass  # Presentation failures cannot change the committed result.
        seen["n"] = max(seen["n"], offset + len(events))

    def status(self, operation_id: str) -> dict:
        row = self._roundtrip({"token": self.token, "method": "status", "operation_id": operation_id, "desk": self.desk})
        if row.get("desk", self.desk) != self.desk:
            return {"ok": False, "error": "unknown operation", "operation_id": operation_id}
        return row

    def _read(self, name, *args):
        from .trade_rpc import encode_value, decode_result
        reply = self._roundtrip({"token": self.token, "method": "call", "desk": self.desk,
                                 "name": name, "args": encode_value(list(args))})
        if not reply.get("ok"):
            if reply.get("invalid_plan"):
                raise ValueError(reply["error"])
            raise RuntimeError(reply.get("error") or "read failed")
        return decode_result(name, reply["result"])

    def list_exchanges(self):
        return self._read("list_exchanges")

    def list_accounts(self, exchange):
        return self._read("list_accounts", exchange)

    def capabilities(self, exchange):
        return self._read("capabilities", exchange)

    def ladder_max_orders_per_instrument(self, exchange):
        return self._read("ladder_max_orders_per_instrument", exchange)

    def plan_ladder(self, request):
        return self._read("plan_ladder", request)

    def plan_protection(self, **kwargs):
        return self._read("plan_protection", kwargs)

    def progress_capability(self, exchange):
        return self._read("progress_capability", exchange)

    def reconcile_ladder(self, exchange, account, symbol, execution_id):
        return self._read("reconcile_ladder", exchange, account, symbol, execution_id)

    def reconcile_orders(self, exchange, account, symbol, scope):
        return self._read("reconcile_orders", exchange, account, symbol, scope)

    def preview_price(self, exchange, price, size_decimals):
        return self._read("preview_price", exchange, price, size_decimals)

    def preview_ladder_children(self, exchange, params):
        return self._read("preview_ladder_children", exchange, params)

    def health(self) -> dict:
        reply = self._roundtrip({"token": self.token, "method": "health"})
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error") or "health failed")
        return reply

    def _roundtrip(self, body: dict) -> dict:
        import json
        import socket
        from decimal import Decimal
        def decimal_string(value):
            if isinstance(value, Decimal):
                return str(value)
            raise TypeError("unsupported request value")
        wire = json.dumps(body, default=decimal_string, allow_nan=False).encode() + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(self.timeout_s)
            conn.connect(self.socket_path)
            conn.sendall(wire)
            with conn.makefile("rb") as stream:
                raw = stream.readline()
        if not raw.endswith(b"\n"):
            raise ConnectionError("incomplete backend reply")
        return json.loads(raw)


def frontend_client(name: str, perp, spot=None, *, desk="perp"):
    """One client per frontend. Default is the shared in-process desk."""
    import os
    socket_path = os.environ.get("TRADE_BACKEND_SOCKET", "").strip()
    if not socket_path:
        return spot if desk == "spot" and spot is not None else perp
    token_path = os.environ.get("TRADE_BACKEND_TOKEN", "")
    if not token_path:
        raise RuntimeError(f"{name} backend socket is set but no token path is configured")
    from .trade_runtime_identity import attest_frontend
    client = SocketTradeClient(socket_path, token_path, desk=desk)
    attest_frontend(name, client)
    return client


