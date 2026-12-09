"""Trade client and backend. No live exchanges."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from plugins.trade.canonical import make_success
from plugins.trade.trade_client import InProcessTradeClient, SocketTradeClient, frontend_client
from plugins.trade.trade_backend import TradeBackend, release_ownership


def _allow_local_socket(monkeypatch):
    import plugins.trade.tests.conftest as guard
    import tempfile
    original = guard._is_loopback
    tmp = Path(tempfile.gettempdir()).resolve()

    def local_or_test_unix(address):
        if isinstance(address, str) and address.endswith('/trade.sock'):
            path = Path(address).resolve()
            if path.is_relative_to(tmp) and any(p.startswith('pytest-') for p in path.relative_to(tmp).parts):
                return True
        return original(address)

    monkeypatch.setattr(guard, '_is_loopback', local_or_test_unix)


def test_fixture_unix_exception_does_not_allow_network_or_production_socket(tmp_path, monkeypatch):
    from plugins.trade.tests import conftest as guard
    _allow_local_socket(monkeypatch)
    assert guard._is_loopback(str(tmp_path / 'trade.sock'))
    assert not guard._is_loopback(('192.0.2.17', 443))
    assert not guard._is_loopback('/run/kam-trade-backend/trade.sock')


def enabled_backend(desk, root, monkeypatch):
    from plugins.trade import execution_owner
    monkeypatch.setattr(execution_owner, 'STATE_DIR', root)
    execution_owner.initialize_legacy(root)
    backend = TradeBackend(perp=desk, root=root, runtime_dir=root/"runtime", fence_check=lambda: True)
    backend.start()
    backend.acquire_execution()
    backend.enable_live_writes()
    return backend


def displayed(client, request):
    from plugins.trade.confirmation import apply_confirmation
    preview = dict(request, desk=client.desk)
    client.register_preview(preview)
    return apply_confirmation(preview)


class Desk:
    def __init__(self):
        self.calls = []

    def list_exchanges(self):
        return ["demo"]

    def list_accounts(self, exchange):
        return ["a1"]

    def capabilities(self, exchange):
        return ["balance"]

    def ladder_max_orders_per_instrument(self, exchange):
        return 10

    def execute(self, request):
        self.calls.append(dict(request))
        return make_success(
            operation=request["operation"],
            exchange=request["exchange"],
            account=request["account"],
        )


def test_in_process_client_delegates_without_changing_the_request():
    desk = Desk()
    client = InProcessTradeClient(perp=desk)
    result = client.execute({"operation": "balance", "exchange": "demo", "account": "a1"})
    assert result.success is True
    assert desk.calls == [{"operation": "balance", "exchange": "demo", "account": "a1"}]
    assert client.list_exchanges() == ["demo"]
    assert client.capabilities("demo") == ["balance"]


def test_duplicate_operation_id_does_not_execute_twice(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    desk = Desk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        request = {"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-1"}
        first = client.execute(request)
        second = client.execute(request)
        assert first.success is True
        assert second.success is True
        assert len(desk.calls) == 1
        assert oct(backend.socket_path.stat().st_mode & 0o777) == "0o600"
    finally:
        backend.stop()


def test_second_backend_cannot_take_the_execution_lock(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    first = TradeBackend(perp=Desk(), root=tmp_path)
    first.start()
    try:
        second = TradeBackend(perp=Desk(), root=tmp_path)
        try:
            second.start()
            raised = False
        except RuntimeError:
            raised = True
        assert raised is True
    finally:
        first.stop()


def test_missing_socket_does_not_fall_back_to_a_local_engine(tmp_path):
    client = SocketTradeClient(tmp_path / "missing.sock", tmp_path / "missing-token")
    try:
        client.execute({"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-9"})
        raised = False
    except Exception:
        raised = True
    assert raised is True


def test_restart_marks_interrupted_read_rejected_and_does_not_resubmit(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    journal = tmp_path / "operations.jsonl"
    # Produce an authentic admission row and retain exactly the crash prefix.
    first = TradeBackend(Desk(), tmp_path)
    first.start()
    req = {"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-stuck"}
    try:
        SocketTradeClient(first.socket_path, first.token_path).execute(req)
    finally:
        first.stop()
    journal.write_bytes(journal.read_bytes().splitlines(keepends=True)[0])
    desk = Desk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        reply = client.status("op-stuck")
        assert reply["state"] == "rejected"
        again = client.execute({
            "operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-stuck",
        })
        assert again.success is False
        assert len(desk.calls) == 0
    finally:
        backend.stop()


def test_drain_rejects_new_execution(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    desk = Desk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        backend.drain()
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        health = client.health()
        assert health["draining"] is True
        try:
            client.execute({"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-d"})
            rejected = False
        except RuntimeError:
            rejected = True
        assert rejected is True
        assert desk.calls == []
    finally:
        backend.stop()


def test_ownership_transfer_is_blocked_while_work_is_ambiguous(tmp_path):
    journal = tmp_path / "operations.jsonl"
    journal.write_text(json.dumps({"operation_id": "op-a", "state": "ambiguous"}) + "\n", encoding="utf-8")
    try:
        release_ownership(tmp_path)
        blocked = False
    except RuntimeError:
        blocked = True
    assert blocked is True


def test_frontends_share_one_in_process_engine_unless_a_socket_is_configured(monkeypatch):
    monkeypatch.delenv("TRADE_BACKEND_SOCKET", raising=False)
    desk = Desk()
    telegram = frontend_client("telegram", perp=desk)
    web = frontend_client("webtrade", perp=desk)
    web2 = frontend_client("webtrade2", perp=desk)
    telegram.execute({"operation": "balance", "exchange": "demo", "account": "a1"})
    web.execute({"operation": "balance", "exchange": "demo", "account": "a1"})
    assert telegram is web is web2 is desk
    assert len(desk.calls) == 2


def test_bad_token_is_rejected(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    backend = TradeBackend(perp=Desk(), root=tmp_path)
    backend.start()
    try:
        token = tmp_path / "wrong"
        token.write_text("nope", encoding="utf-8")
        client = SocketTradeClient(backend.socket_path, token)
        try:
            client.health()
            rejected = False
        except RuntimeError as exc:
            rejected = "unauthorized" in str(exc)
        assert rejected is True
    finally:
        backend.stop()


def test_disconnect_does_not_cancel_or_resubmit(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    import threading
    started = threading.Event()
    release = threading.Event()

    class Waiting(Desk):
        def execute(self, request):
            started.set()
            release.wait(timeout=2)
            return super().execute(request)

    desk = Waiting()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path, timeout_s=0.05)
        request = {"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-wait"}
        pending = client.execute(request)
        assert pending.success is False
        assert started.wait(timeout=1)
        release.set()
        # The original call must not be sent again. Status is the recovery path.
        for _ in range(20):
            row = client.status("op-wait")
            if row.get("state") == "complete":
                break
        assert row["state"] == "complete"
        assert len(desk.calls) == 1
    finally:
        release.set()
        backend.stop()


def test_second_client_sees_the_same_progress_events(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    desk = Desk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        first = SocketTradeClient(backend.socket_path, backend.token_path)
        second = SocketTradeClient(backend.socket_path, backend.token_path)
        first.execute({"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-p"})
        row = second.status("op-p")
        kinds = [event["kind"] for event in row["events"]]
        assert kinds == ["started", "complete"]
    finally:
        backend.stop()


