"""Stable preview identity and ownership transition."""
import threading

from plugins.trade.confirmation import bind_preview, confirmation_fingerprint
from plugins.trade.trade_backend import TradeBackend
from plugins.trade.trade_client import SocketTradeClient
from plugins.trade.tests.test_unified_trade_backend import Desk, _allow_local_socket
from plugins.trade.wizard import TradeWizard


def _wizard(desk):
    wizard = TradeWizard(tradedesk=desk)
    state = wizard._state_for(("chat",))
    state.exchange = "demo"
    state.account = "a1"
    state.symbol = "BTC"
    state.order = {"symbol": "BTC", "side": "buy", "order_type": "limit", "volume": "1", "price": "10"}
    return wizard


def _start_enabled(desk, root, monkeypatch):
    from plugins.trade import execution_owner
    monkeypatch.setattr(execution_owner, 'owner_path', lambda: root / 'owner.json')
    execution_owner.initialize_legacy(root)
    backend = TradeBackend(perp=desk, root=root, fence_check=lambda: True)
    import sys
    guard = next(m for n, m in sys.modules.items() if n.endswith('conftest') and hasattr(m, '_is_loopback'))
    monkeypatch.setattr(guard, '_is_loopback', lambda address: address == str(backend.socket_path))
    backend.start()
    backend.acquire_execution()
    backend.enable_live_writes()
    return backend


def test_double_confirm_reuses_the_preview_operation_id(tmp_path, monkeypatch):
    desk = Desk()
    backend = _start_enabled(desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        wizard = _wizard(client)
        key = ("chat",)
        button = wizard._render_new_order_confirm(key).buttons[0][0]['callback_data']
        first = wizard._state_for(key).order["operation_id"]
        wizard.handle_callback(key, button)
        wizard.handle_callback(key, button)
        assert len(desk.calls) == 1
        assert client.status(first)["state"] == "complete"
    finally:
        backend.stop()


def test_changed_parameters_do_not_execute_the_old_preview():
    wizard = _wizard(Desk())
    button = wizard._render_new_order_confirm(("chat",)).buttons[0][0]["callback_data"]
    old = wizard._state_for(("chat",)).order["operation_id"]
    wizard._state_for(("chat",)).order["price"] = "11"
    screen = wizard.handle_callback(("chat",), button)
    assert screen.state == "new_order_confirm"
    assert wizard._state_for(("chat",)).order["operation_id"] == old
    assert wizard._desk.calls == []


def test_a_new_preview_gets_a_new_id_after_completion():
    holder = {}
    fields = {"operation": "new_order", "exchange": "demo", "account": "a1", "symbol": "BTC", "side": "buy", "price": "10"}
    first = bind_preview(holder, fields)
    second = bind_preview(holder, fields)
    third = bind_preview(holder, fields, new=True)
    assert first == second
    assert third != first


def test_concurrent_confirms_execute_once(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    class Waiting(Desk):
        def execute(self, request):
            started.set()
            release.wait(timeout=2)
            return super().execute(request)

    desk = Waiting()
    backend = _start_enabled(desk, tmp_path, monkeypatch)
    try:
        wizard = _wizard(SocketTradeClient(backend.socket_path, backend.token_path))
        button = wizard._render_new_order_confirm(("chat",)).buttons[0][0]["callback_data"]
        errors = []

        def click():
            try:
                wizard.handle_callback(("chat",), button)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=click) for _ in range(2)]
        for thread in threads:
            thread.start()
        assert started.wait(timeout=2)
        release.set()
        for thread in threads:
            thread.join(timeout=2)
        assert errors == []
        assert len(desk.calls) == 1
    finally:
        release.set()
        backend.stop()


def test_timeout_reuses_the_preview_id(tmp_path, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    class Waiting(Desk):
        def execute(self, request):
            started.set()
            release.wait(timeout=2)
            return super().execute(request)

    desk = Waiting()
    backend = _start_enabled(desk, tmp_path, monkeypatch)
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path, timeout_s=0.05)
        wizard = _wizard(client)
        button = wizard._render_new_order_confirm(("chat",)).buttons[0][0]["callback_data"]
        operation_id = wizard._state_for(("chat",)).order["operation_id"]
        pending = wizard.handle_callback(("chat",), button)
        assert started.wait(timeout=1)
        assert "PENDING" in pending.text and operation_id in pending.text
        assert wizard._state_for(("chat",)).order["operation_id"] == operation_id
        release.set()
        import time
        until = time.monotonic() + 2
        while client.status(operation_id)["state"] == "running" and time.monotonic() < until:
            time.sleep(.01)
        row = client.status(operation_id)
        checked = wizard.handle_callback(("chat",), pending.buttons[0][0]["callback_data"])
        assert "COMPLETE" in checked.text and operation_id in checked.text
        assert row["operation_id"] == operation_id
        assert len(desk.calls) == 1
    finally:
        release.set()
        backend.stop()


def test_web_previews_of_the_same_order_get_distinct_ids():
    from plugins.trade.webtrade.preview_plans import PreviewPlanStore
    store = PreviewPlanStore("secret")
    plan = {"kind": "order", "exchange": "demo", "account": "a1", "side": "buy", "final_price": "10", "final_size": "1"}
    first = store.peek(store.issue(dict(plan)))["operation_id"]
    second = store.peek(store.issue(dict(plan)))["operation_id"]
    assert first != second


def test_readonly_start_does_not_take_write_authority(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    owner = tmp_path / "owner.json"
    monkeypatch.setenv("TRADE_EXECUTION_OWNER_FILE", str(owner))
    from plugins.trade import execution_owner as authority
    monkeypatch.setattr(authority, "STATE_DIR", tmp_path)
    authority.initialize_legacy(tmp_path)
    previous = owner.read_bytes()
    backend = TradeBackend(perp=Desk(), root=tmp_path,runtime_dir=tmp_path/"runtime")
    backend.start()
    try:
        assert owner.read_bytes() == previous
        from plugins.trade.tradedesk import TradeDesk
        legacy = TradeDesk()
        agent = Desk()
        legacy._agents = {"demo": agent}
        legacy._loaded = True
        result = legacy.execute({"operation": "new_order", "exchange": "demo", "account": "a1"})
        assert result.success is True
        assert len(agent.calls) == 1
    finally:
        backend.stop()


def test_acquire_refuses_while_a_legacy_write_is_running(tmp_path, monkeypatch):
    import pytest
    from plugins.trade import execution_owner as authority
    monkeypatch.setattr(authority,'STATE_DIR',tmp_path)
    authority.initialize_legacy(tmp_path)
    backend=TradeBackend(Desk(),tmp_path,runtime_dir=tmp_path/"runtime",fence_check=lambda: True); backend.start()
    try:
        prior=backend.owner_file.read_bytes()
        with authority.desk_gate({'operation':'new_order'}) as refused:
            assert refused is None
            with pytest.raises(RuntimeError,match='legacy execution in progress'):
                backend.acquire_execution()
            assert backend.owner_file.read_bytes()==prior
    finally:
        backend.stop()


def test_old_desk_without_socket_cannot_write_after_acquire(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    owner = tmp_path / "owner.json"
    monkeypatch.setenv("TRADE_EXECUTION_OWNER_FILE", str(owner))
    monkeypatch.delenv("TRADE_BACKEND_SOCKET", raising=False)
    from plugins.trade import execution_owner as authority
    monkeypatch.setattr(authority,"STATE_DIR",tmp_path)
    authority.initialize_legacy(tmp_path)
    backend = TradeBackend(perp=Desk(), root=tmp_path, runtime_dir=tmp_path/"runtime", fence_check=lambda: True)
    backend.start()
    backend.acquire_execution()
    try:
        from plugins.trade.tradedesk import TradeDesk
        from plugins.trade.spotdesk import SpotDesk
        perp = TradeDesk()
        spot = SpotDesk()
        perp._agents = {"demo": Desk()}
        spot._agents = {"demo": Desk()}
        perp._loaded = True
        spot._loaded = True
        blocked = perp.execute({"operation": "new_order", "exchange": "demo", "account": "a1"})
        spot_blocked = spot.execute({"operation": "new_order", "exchange": "demo", "account": "a1"})
        assert blocked.error.code == "EXECUTION_OWNED"
        assert spot_blocked.error.code == "EXECUTION_OWNED"
    finally:
        backend.stop()


def test_fingerprint_covers_tp_sl_and_quantity():
    base = {"operation": "set_tp", "exchange": "nado", "account": "main", "symbol": "BTC", "side": "long", "ticket": "T1", "tp_price": "110", "quantity": "1"}
    changed = dict(base)
    changed["tp_price"] = "111"
    assert confirmation_fingerprint(base) != confirmation_fingerprint(changed)
