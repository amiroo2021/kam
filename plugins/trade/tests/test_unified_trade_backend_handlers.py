"""Handler, progress, ownership and reconciliation checks."""
from plugins.trade.confirmation import apply_confirmation, confirmation_fingerprint
from plugins.trade.progress_contract import progress_payload, volume_label
from plugins.trade.progress_formatter import ladder_progress_text
from plugins.trade.trade_backend import TradeBackend, reconcile_operation, release_ownership, transfer_to_legacy
from plugins.trade.trade_client import SocketTradeClient
from plugins.trade.tests.test_unified_trade_backend import Desk, _allow_local_socket, displayed, enabled_backend


def test_socket_progress_reaches_the_existing_formatter(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    payload = progress_payload(
        status="submitting",
        placed=1,
        total=4,
        unsubmitted=3,
        symbol="BTC",
        target_volume="1.5",
        submission_mode="batch",
        confirm_label=volume_label("verify"),
    )
    payload["phase"] = "submitted"
    payload["kind"] = "progress"

    class ProgressDesk(Desk):
        def execute(self, request):
            request["on_progress"](payload)
            return super().execute(request)

    seen = []
    desk = ProgressDesk()
    backend = enabled_backend(desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        request = displayed(client, {
            "operation": "ladder",
            "exchange": "aftermath",
            "account": "main",
            "symbol": "BTC",
            "side": "buy",
            "operation_id": "op-fmt",
        })
        request["on_progress"] = seen.append
        client.execute(request)
        assert seen
        assert ladder_progress_text(seen[0]) == ladder_progress_text(payload)
        assert seen[0]["confirm_label"] == volume_label("verify")
    finally:
        backend.stop()


def test_web_frontends_read_the_same_operation(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    from plugins.trade.webtrade.service import WebTradeService
    from plugins.trade.webtrade2.service import WebTrade2Service

    desk = Desk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        client.execute({"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-web"})
        web = WebTradeService(desk=client)
        web2 = WebTrade2Service(desk=client)
        assert web.operation_progress("op-web")["state"] == "complete"
        assert web2.operation_progress("op-web")["operation_id"] == "op-web"
    finally:
        backend.stop()


def test_modified_confirmation_is_rejected(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    desk = Desk()
    backend = enabled_backend(desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        sealed = displayed(client, {"operation": "new_order", "exchange": "demo", "account": "a1", "side": "buy", "price": "1", "operation_id": "op-mod"})
        sealed["price"] = "2"
        try:
            client.execute(sealed)
            rejected = False
        except RuntimeError as exc:
            rejected = "payload conflict" in str(exc) or "confirmation mismatch" in str(exc)
        assert rejected is True
        assert desk.calls == []
    finally:
        backend.stop()


def test_replay_does_not_execute_again(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    desk = Desk()
    backend = enabled_backend(desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        request = displayed(client, {"operation": "new_order", "exchange": "demo", "account": "a1", "operation_id": "op-replay"})
        client.execute(request)
        client.execute(request)
        assert len(desk.calls) == 1
    finally:
        backend.stop()


def test_backend_mode_without_owner_file_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADE_BACKEND_SOCKET", str(tmp_path / "missing.sock"))
    monkeypatch.setenv("TRADE_EXECUTION_OWNER_FILE", str(tmp_path / "missing-owner.json"))
    from plugins.trade.tradedesk import TradeDesk
    legacy = TradeDesk()
    legacy._agents = {"demo": Desk()}
    legacy._loaded = True
    blocked = legacy.execute({"operation": "new_order", "exchange": "demo", "account": "a1"})
    assert blocked.error.code == "EXECUTION_OWNER_INVALID"


def test_stale_owner_does_not_enable_a_second_writer(tmp_path, monkeypatch):
    owner = tmp_path / "owner.json"
    owner.write_text('{"owner":"backend","token":"t","pid":999999}\n', encoding="utf-8")
    monkeypatch.setenv("TRADE_EXECUTION_OWNER_FILE", str(owner))
    from plugins.trade.tradedesk import TradeDesk
    desk = Desk()
    legacy = TradeDesk()
    legacy._agents = {"demo": desk}
    legacy._loaded = True
    blocked = legacy.execute({"operation": "cancel_orders", "exchange": "demo", "account": "a1"})
    assert blocked.error.code == "EXECUTION_OWNER_INVALID"  # obsolete, untrusted owner location
    assert desk.calls == []


def test_reconcile_does_not_resubmit_and_then_allows_transfer(tmp_path, monkeypatch):
    import json
    import pytest
    _allow_local_socket(monkeypatch)
    class Interrupted(Desk):
        def execute(self, req):
            self.calls.append(req)
            raise RuntimeError('recording venue lost reply')
    desk=Interrupted(); backend=enabled_backend(desk,tmp_path,monkeypatch)
    try:
        client=SocketTradeClient(backend.socket_path, backend.token_path)
        req=displayed(client,dict(operation='new_order',exchange='demo',account='a1',operation_id='op-a'))
        client.execute(req); backend.drain()
        assert backend.reconcile('op-a')['state']=='ambiguous'
        with pytest.raises(RuntimeError): backend.transfer_to_legacy()
        assert backend.reconcile('op-a','rejected','fixture venue receipt')['state']=='reconciled_rejected'
        backend.transfer_to_legacy()
        assert json.loads(backend.owner_file.read_text())['owner']=='legacy'
        assert len(desk.calls)==1
    finally:
        backend.stop()


def test_wizard_and_webtrade_handlers_use_the_socket(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    from plugins.trade.wizard import TradeWizard
    from plugins.trade.webtrade.service import WebTradeService

    class HandlerDesk(Desk):
        def list_exchanges(self):
            return ["demo"]

        def list_accounts(self, exchange):
            return [{"account": "a1"}]

    desk = HandlerDesk()
    backend = enabled_backend(desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        wizard = TradeWizard(tradedesk=client)
        state = wizard._state_for(("chat",))
        state.exchange = "demo"
        state.account = "a1"
        state.symbol = "BTC"
        state.order = {"symbol": "BTC", "side": "buy", "order_type": "limit", "volume": "1", "price": "10"}
        preview = wizard._render_new_order_confirm(("chat",))
        wizard.handle_callback(("chat",), preview.buttons[0][0]['callback_data'])
        web = WebTradeService(desk=client)
        preview = web._execute_write("set_tp", "demo", "a1", {"symbol": "BTC", "side": "long", "price":"120"})
        assert len(desk.calls)==1  # preview, not execution
        web.execute_preview(preview['preview_id'])
        assert len(desk.calls) == 2
        assert desk.calls[0]["operation"] == "new_order"
        assert desk.calls[1]["operation"] == "set_tp"
    finally:
        backend.stop()


def test_production_writes_go_through_the_desk_gate():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    offenders = []
    for path in root.rglob("*.py"):
        if "tests" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "agent.execute(" in text and path.name not in {"tradedesk.py", "spotdesk.py"}:
            offenders.append(str(path))
    assert offenders == []
