"""Exercise migrated frontends against a private socket and synthetic desks."""
from decimal import Decimal
from pathlib import Path

import pytest

from plugins.trade.canonical import CanonicalBalance, CanonicalPosition, CanonicalResponse
from plugins.trade.trade_backend import TradeBackend
from plugins.trade.trade_client import SocketTradeClient


class Desk:
    def __init__(self, market):
        self.market = market
        self.calls = []

    def list_exchanges(self):
        return ["overlap"]

    def list_accounts(self, exchange):
        return ["shared"]

    def capabilities(self, exchange):
        return ["balance", "ladder"]

    def execute(self, req):
        self.calls.append(req)
        return CanonicalResponse(True, req["operation"], req["exchange"], req["account"],
                                 balance=CanonicalBalance("7", self.market))

    def plan_ladder(self, req):
        return CanonicalResponse(True, "plan_ladder", "overlap", "shared",
                                 data={"price": req["price"]},
                                 positions=[CanonicalPosition("X", "short", "1", "2", "0", tickets=["ticket"])])


@pytest.fixture
def wire(tmp_path, monkeypatch):
    import sys
    from plugins.trade.execution_owner import initialize_legacy
    initialize_legacy(tmp_path)
    backend = TradeBackend(Desk("PERP"), tmp_path, Desk("SPOT"))
    assert Path(sys.modules[TradeBackend.__module__].__file__).resolve().parents[1] == Path(__file__).resolve().parents[2]
    guard = next(m for n, m in sys.modules.items() if n.endswith("conftest") and hasattr(m, "_is_loopback"))
    monkeypatch.setattr(guard, "_is_loopback", lambda addr: addr == str(backend.socket_path))
    backend.start()
    try:
        monkeypatch.setenv("TRADE_BACKEND_SOCKET", str(backend.socket_path))
        monkeypatch.setenv("TRADE_BACKEND_TOKEN", str(backend.token_path))
        yield backend
    finally:
        backend.stop()


def test_tradespot_handlers_route_overlapping_account_to_spot(wire):
    from plugins.trade.tradespot_wizard import TradeSpotWizard
    wizard = TradeSpotWizard()
    chat = ("synthetic",)
    wizard.open(chat)
    wizard.handle_callback(chat, "exchange:overlap")
    wizard.handle_callback(chat, "account:shared")
    screen = wizard.handle_callback(chat, "action:balance")
    assert "7 SPOT" in screen.text
    assert len(wire.spot.calls) == 1 and not wire.perp.calls


def test_typed_planning_and_method_allowlist(wire):
    client = SocketTradeClient(wire.socket_path, wire.token_path, desk="spot")
    price = Decimal("101.000000000000000000001")
    plan = client.plan_ladder({"price": price})
    assert plan.positions[0].tickets == ["ticket"] and plan.positions[0].side == "short"
    assert plan.data["price"] == price
    assert not client._roundtrip({"token": client.token, "method": "call", "desk": "spot",
                                  "name": "execute", "args": [{}]})["ok"]


def test_write_requires_preview_identity_before_transport(wire):
    client = SocketTradeClient(wire.socket_path, wire.token_path)
    with pytest.raises(RuntimeError, match="operation_id"):
        client.execute({"operation": "new_order", "confirmed": True})
    assert not wire.perp.calls and not wire.spot.calls


@pytest.mark.parametrize("site", ["trademenu", "webtrade", "webtrade2"])
def test_status_is_authenticated_and_reads_backend_receipt(site, wire, monkeypatch):
    from fastapi.testclient import TestClient
    import importlib
    monkeypatch.setenv("WEB_PASSWORD", "synthetic-only")
    monkeypatch.setenv("TRADE_WEB_PASSWORD", "synthetic-only")
    monkeypatch.setenv("TRADE_WEB_SESSION_SECRET", "synthetic-only-session")
    monkeypatch.setenv("WEB_SESSION_SECRET", "synthetic-only-session")
    desk = SocketTradeClient(wire.socket_path, wire.token_path)
    desk.execute(dict(operation="balance", exchange="overlap", account="shared", operation_id="receipt"))
    app = importlib.import_module(f"plugins.trade.{site}.app")
    if site == "trademenu":
        server = app.create_app(service=app.TradeMenuService(desk=desk))
    elif site == "webtrade":
        server = app.create_app(service=app.WebTradeService(desk=desk))
    else:
        server = app.create_app(config=app.WebTrade2Config(password="synthetic-only", session_secret="test"),
                                service=app.WebTrade2Service(desk=desk))
    http = TestClient(server)
    url = "/api/operations/receipt"
    assert http.get(url).status_code == 401
    assert http.post("/login", data={"password": "synthetic-only"}, follow_redirects=False).status_code == 303
    assert "/operation-receipts.js" in http.get("/").text
    assert "tradeReceipts" in http.get("/operation-receipts.js").text
    assert "tradeReceipts?.watch(" in http.get("/static/app.js").text
    row = http.get(url).json()
    assert row["operation_id"] == "receipt" and row["state"] == "complete"
    assert "fingerprint" not in row and row["result"]["balance"]["unit"] == "PERP"


def test_protection_plan_precision_and_capacity_through_wire(wire):
    from plugins.trade.tradedesk import TradeDesk
    from plugins.trade.summative_protection import ProtectionTarget, ProtectionPlan
    desk = TradeDesk()
    desk._loaded = True
    desk._agents = {"overlap": type("Agent", (), {"ladder_max_orders_per_instrument": lambda self: 23})()}
    wire.perp = desk
    client = SocketTradeClient(wire.socket_path, wire.token_path)
    assert client.ladder_max_orders_per_instrument("overlap") == 23
    px = Decimal("101.01000000000000001")
    target = ProtectionTarget("nado", "shared", native_symbol="XYZ", side="long", ticket="T", size=Decimal("1.000000000001"))
    plan = client.plan_protection(operation="set_tp", instrument_key="XYZ", direction="long", price=px, candidates=[target])
    assert isinstance(plan, ProtectionPlan) and plan.requested_price == px
    assert plan.targets == [target]


def test_spot_reconcile_handler_loads_exact_record_on_backend(wire):
    from plugins.trade.spotdesk import SpotDesk
    from plugins.trade.tradespot_wizard import TradeSpotWizard

    class Agent:
        def _ladder_load_record(self, account, ident):
            assert (account, ident) == ("shared", "exec1")
            return dict(execution_id=ident, account=account, exchange="overlap", exchange_symbol="PAIR", side="BUY",
                        children=[{"client_order_id": "c1"}])

        def execute(self, req):
            assert req["operation"] == "ladder_reconcile" and req["expected_client_order_ids"] == ["c1"]
            return CanonicalResponse(True, "ladder_reconcile", "overlap", "shared", data={"summary": {"NOT_FOUND": 1}})

    spot = SpotDesk()
    spot._loaded = True
    spot._agents = {"overlap": Agent()}
    wire.spot = spot
    wizard = TradeSpotWizard()
    chat = ("chat",)
    state = wizard._state_for(chat)
    state.state, state.exchange, state.account = "ladder_result", "overlap", "shared"
    state.ladder_execution_id = "exec1"
    state.selected_instrument = {"symbol": "PAIR"}
    output = wizard.handle_callback(chat, "ladder_reconcile:by_execution_id").text
    assert "Not found: 1" in output and "UNKNOWN" in output and not wire.perp.calls


def test_real_progress_pump_edits_before_completion_and_recovers_timeout(wire, monkeypatch):
    import asyncio
    import sys
    import threading
    import time
    from types import SimpleNamespace
    from plugins.trade.progress_dispatcher import dispatch_ladder_progress
    from plugins.trade.confirmation import bind_preview
    from plugins.trade.tradespot_wizard import TradeSpotWizard, Screen
    from plugins.trade.spotdesk import SpotDesk
    from plugins.trade import execution_owner

    # Only the Telegram presentation primitives and exchange adapter are synthetic.
    monkeypatch.setitem(sys.modules, "plugins.platforms.telegram.adapter", SimpleNamespace(
        InlineKeyboardButton=lambda label, **kw: dict(label=label, **kw), InlineKeyboardMarkup=lambda rows: rows))
    done = threading.Event()
    edited = threading.Event()
    class Agent:
        calls = 0
        AGENT_LADDER_PROGRESS_MODE = "batch"
        AGENT_LADDER_VERIFY_MODE = "accepted"
        def capabilities(self): return ["ladder"]
        def execute(self, request):
            self.calls += 1
            request["on_progress"](dict(status="submitting", placed=1, total=2, accepted_volume="1", symbol="XYZ",
                                         submission_mode="batch", confirm_label="Accepted volume"))
            assert edited.wait(2)
            time.sleep(.15)  # Original execute socket is now closed; status must finish the job.
            done.set()
            return CanonicalResponse(True, "ladder", "overlap", "shared")
    agent = Agent()
    desk = SpotDesk(); desk._loaded = True; desk._agents = {"overlap": agent}; wire.spot = desk
    monkeypatch.setattr(execution_owner, "owner_path", lambda: wire.owner_file)
    wire._fence_check = lambda: True
    wire.acquire_execution(); wire.enable_live_writes()
    wizard = TradeSpotWizard(); wizard._desk.timeout_s = .05
    key = ("fixture",); state = wizard._state_for(key)
    state.exchange = "overlap"; state.account = "shared"; state.state = "ladder_preview"
    state.ladder_order_count = 2; state.selected_instrument = {"symbol": "XYZ"}
    fields = dict(operation="ladder", exchange="overlap", account="shared", children=[{"price": "1"}])
    bind_preview(state.write_preview, fields, desk="spot", client=wizard._desk, operation_id="progress-test")
    def confirm(key, suffix):
        response, error = wizard._confirmed_write(state, fields, "progress-test", "ladder_result")
        assert error is None and response.success
        return Screen("finished", [[{"text": "Back", "callback_data": "back"}]], "ladder_result")
    wizard.handle_callback = confirm
    async def run():
        rendered = asyncio.Event()
        class Query:
            async def edit_message_text(self, text, reply_markup=None):
                if "1/2" in text and "Accepted volume" in text and not done.is_set(): edited.set()
                if text == "finished" and reply_markup[0][0]["callback_data"] == "tradespot:back": rendered.set()
        assert await dispatch_ladder_progress(None, Query(), key, "ladder_confirm:progress-test", wizard)
        await asyncio.wait_for(rendered.wait(), 5)
    asyncio.run(run())
    assert edited.is_set() and done.is_set() and agent.calls == 1


def test_bound_write_keeps_original_desk_id_and_sealed_fields(wire, monkeypatch):
    from plugins.trade.confirmation import apply_confirmation
    from plugins.trade import execution_owner
    monkeypatch.setattr(execution_owner, "owner_path", lambda: wire.owner_file)
    wire._fence_check = lambda: True
    wire.acquire_execution(); wire.enable_live_writes()
    client = SocketTradeClient(wire.socket_path, wire.token_path, desk="spot")
    fields = dict(operation="new_order", exchange="overlap", account="shared", desk="spot",
                  operation_id="sealed", side="buy", dry_run=True, children=[{"qty":"1.00"}])
    client.register_preview(fields)
    sealed = apply_confirmation(fields)
    with pytest.raises(RuntimeError):
        SocketTradeClient(wire.socket_path, wire.token_path).execute(sealed)
    with pytest.raises(RuntimeError):
        client.execute(dict(sealed, dry_run=False))
    with pytest.raises(RuntimeError):
        client.execute(dict(sealed, operation_id="replacement"))
    assert not wire.perp.calls and not wire.spot.calls
    assert client.execute(sealed).success
    assert len(wire.spot.calls) == 1 and wire.spot.calls[0]["dry_run"] is True


def test_legacy_client_binds_spot_without_per_call_override():
    from plugins.trade.trade_client import InProcessTradeClient
    perp, spot = Desk("PERP"), Desk("SPOT")
    client = InProcessTradeClient(perp, spot, desk="spot")
    req = dict(operation="balance", exchange="overlap", account="shared")
    assert client.execute(req).balance.unit == "SPOT"
    assert not perp.calls
    with pytest.raises((TypeError, RuntimeError)):
        client.execute(req, desk="perp")


def test_ui_callback_exception_does_not_mask_venue_result(wire):
    client = SocketTradeClient(wire.socket_path, wire.token_path)
    original = wire.perp.execute
    def emit(req):
        req["on_progress"]({"placed": 1, "total": 2})
        return original(req)
    wire.perp.execute = emit
    def broken(_): raise RuntimeError("telegram disconnected")
    result = client.execute(dict(operation="balance", exchange="overlap", account="shared", on_progress=broken))
    assert result.success and len(wire.perp.calls) == 1


def test_webtrade2_candles_is_a_read_on_a_readonly_backend(wire):
    from plugins.trade.webtrade2.service import WebTrade2Service
    assert WebTrade2Service().candles("overlap", "shared", "PAIR")["success"]
    assert [r["operation"] for r in wire.perp.calls] == ["candles"]


def test_positions_management_screen_is_a_read_on_a_readonly_backend(wire):
    from plugins.trade.wizard import TradeWizard
    wizard = TradeWizard()
    key = ("synthetic",)
    state = wizard._state_for(key)
    state.exchange, state.account, state.state = "overlap", "shared", "action"
    out = wizard._render_positions_management(key, refresh=True)
    assert out.state == "positions_management"
    assert [r["operation"] for r in wire.perp.calls] == ["positions_management"]


def test_http_confirm_can_be_followed_while_the_worker_is_running(wire, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from fastapi.testclient import TestClient
    from plugins.trade import execution_owner
    from plugins.trade.webtrade.app import create_app
    from plugins.trade.webtrade.service import WebTradeService
    monkeypatch.setenv("WEB_PASSWORD", "synthetic-only")
    monkeypatch.setenv("WEB_SESSION_SECRET", "synthetic-session")
    monkeypatch.setattr(execution_owner, "owner_path", lambda: wire.owner_file)
    wire._fence_check = lambda: True
    wire.acquire_execution(); wire.enable_live_writes()
    emitted, release = Event(), Event()
    original = wire.perp.execute
    def slow(req):
        req["on_progress"]({"placed": 1, "total": 2})
        emitted.set()
        assert release.wait(4)
        return original(req)
    wire.perp.execute = slow
    svc = WebTradeService(desk=SocketTradeClient(wire.socket_path, wire.token_path))
    with TestClient(create_app(service=svc)) as http, ThreadPoolExecutor(max_workers=1) as workers:
        http.post("/login", data={"password": "synthetic-only"}, follow_redirects=False)
        headers = {"X-CSRF-Token": http.get("/api/session").json()["csrf"]}
        preview = http.post("/api/position/set_tp", headers=headers, json=dict(exchange="overlap", account="shared",
                            symbol="PAIR", side="long", price="101")).json()
        receipt = "/api/operations/" + preview["operation_id"]
        submit = workers.submit(http.post, "/api/trade/execute", headers=headers, json={"preview_id": preview["preview_id"]})
        try:
            assert emitted.wait(3)
            row = http.get(receipt).json()
            assert row["state"] == "running" and row["events"][-1]["placed"] == 1
            assert not submit.done()
        finally:
            release.set()
        assert submit.result().json()["success"]
        assert http.get(receipt).json()["state"] == "complete"
        assert len(wire.perp.calls) == 1


def test_nested_canonical_read_round_trip_preserves_optional_fields(wire):
    from plugins.trade.canonical import CanonicalMarketPrice, CanonicalTickersBatch
    price = CanonicalMarketPrice(requested_symbol="PAIR", market="perp", mark_price="1.000000000000000011")
    snapshots = CanonicalTickersBatch({"PAIR": price}, failed_symbols=("other",))
    def read(req):
        return CanonicalResponse(True, "get_tickers", "overlap", "shared", tickers_batch=snapshots,
                                 data={"fraction": Decimal(".0000000000000123")})
    wire.perp.execute = read
    client = SocketTradeClient(wire.socket_path, wire.token_path)
    result = client.execute(dict(operation="get_tickers", exchange="overlap", account="shared"))
    assert result.tickers_batch == snapshots and result.positions is None
    assert result.tickers_batch.tickers["PAIR"].oracle_price is None
    assert result.data["fraction"] == Decimal(".0000000000000123")


def test_spot_open_and_history_stay_account_scoped_and_read_only(wire):
    from plugins.trade.spotdesk import SpotDesk
    from plugins.trade.tradespot_wizard import TradeSpotWizard
    calls = []
    class Synthetic:
        def execute(self, req):
            assert req["operation"] == "open_orders"
            calls.append((req["account"], req["symbol"], req["operation"]))
            return CanonicalResponse(True, "open_orders", "mexc", "shared", data={"orders": [{"client_order_id":"OPEN"}]})
        def _lookup_credentials(self, account): return {"account": account}
        def _signed_request(self, scope, method, path, params):
            assert method == "GET" and path == "/api/v3/allOrders"
            calls.append((scope["account"], params["symbol"], method))
            return [{"clientOrderId": "FILLED_CHILD", "status": "FILLED"}]
    desk = SpotDesk(); desk._loaded = True; desk._agents = {"mexc": Synthetic()}; wire.spot = desk
    wizard = TradeSpotWizard(); key = ("synthetic",); state = wizard._state_for(key)
    state.exchange, state.account, state.state = "mexc", "shared", "ladder_result"
    state.selected_instrument = {"symbol": "PAIR"}
    for scope, cid in [("open_orders", "OPEN"), ("all_orders", "FILLED_CHILD")]:
        assert cid in wizard.handle_callback(key, "ladder_reconcile:" + scope).text
    assert calls == [("shared", "PAIR", "open_orders"), ("shared", "PAIR", "GET")] and not wire.perp.calls


def test_lost_conflict_reply_cannot_return_another_requests_result(wire):
    client = SocketTradeClient(wire.socket_path, wire.token_path)
    first = dict(operation="balance", exchange="overlap", account="shared", operation_id="same-id")
    assert client.execute(first).success
    original = client._roundtrip
    def lose_reply(body):
        reply = original(body)
        if body["method"] == "execute":
            assert not reply["ok"] and "conflict" in reply["error"]
            raise ConnectionError("discard this response")
        return reply
    client._roundtrip = lose_reply
    with pytest.raises(RuntimeError, match="conflict"):
        client.execute(dict(first, account="other"))
    assert len(wire.perp.calls) == 1
