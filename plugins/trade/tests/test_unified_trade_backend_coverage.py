"""Coverage for serialization, ownership, progress and frontend seams."""
from decimal import Decimal

import pytest

from plugins.trade import tests as trade_tests
from plugins.trade.canonical import (
    CanonicalBalance,
    CanonicalError,
    CanonicalLadderResult,
    CanonicalMarketPrice,
    CanonicalOrderResult,
    CanonicalPosition,
    CanonicalResponse,
    CanonicalTickersBatch,
)
from plugins.trade.canonical_codec import response_from_dict
from plugins.trade.execution_owner import write_owner
from plugins.trade.summative_protection import Exclusion, ProtectionPlan, ProtectionTarget
from plugins.trade.canonical_codec import protection_plan_from_dict, protection_plan_to_dict
from plugins.trade.confirmation import apply_confirmation
from plugins.trade.trade_backend import TradeBackend, release_ownership
from plugins.trade.trade_client import SocketTradeClient, frontend_client
from plugins.trade.tests.test_unified_trade_backend import Desk, _allow_local_socket


def _sample_response() -> CanonicalResponse:
    price = CanonicalMarketPrice(requested_symbol="BTC", market="perp", symbol="BTC", mark_price="101", price="100.5")
    return CanonicalResponse(
        success=True,
        operation="positions_orders",
        exchange="nado",
        account="main",
        balance=CanonicalBalance(value="1.25", unit="USD"),
        positions=[CanonicalPosition(symbol="BTC", side="long", size="0.10", entry_price="100.5", pnl="0.05", tp="110", sl=None, mark="101", tickets=["T1"])],
        open_order_count=2,
        market_price=price,
        tickers_batch=CanonicalTickersBatch(tickers={"BTC": price}, failed_symbols=("ETH",), stale_symbols=()),
        order=CanonicalOrderResult(symbol="BTC", side="buy", order_type="limit", requested_volume="1", requested_price="100.5", submitted_volume="1", submitted_price="100.5", verified=False, exchange_order_id="1"),
        ladder=CanonicalLadderResult(symbol="BTC", side="buy", distribution="equal", requested_order_count=2, submitted_order_count=1, requested_volume="2", submitted_volume="1", batch_count=1, verified=False, child_order_ids=["1"]),
        order_state="open",
        error=CanonicalError(code="PARTIAL", message="one rejected", exchange_reason="one child rejected"),
    )


def test_canonical_round_trip_keeps_typed_fields_and_unknown_values():
    original = _sample_response()
    rebuilt = response_from_dict(original.to_dict())
    assert rebuilt.to_dict() == original.to_dict()
    assert isinstance(rebuilt.positions[0], CanonicalPosition)
    assert rebuilt.positions[0].sl is None
    assert rebuilt.positions[0].tickets == ["T1"]
    assert isinstance(rebuilt.tickers_batch.tickers["BTC"], CanonicalMarketPrice)


def test_protection_plan_round_trip_keeps_decimal_precision():
    plan = ProtectionPlan(
        operation="set_tp",
        instrument_key="BTC",
        direction="long",
        requested_price=Decimal("100.10"),
        rounded_price=Decimal("100.1"),
        tick=Decimal("0.1"),
        targets=[ProtectionTarget(exchange="nado", account="main", native_symbol="BTC", side="long", ticket="T1")],
        exclusions=[Exclusion(exchange="nado", account="main", reason="unsupported")],
    )
    restored = protection_plan_from_dict(protection_plan_to_dict(plan), ProtectionPlan, ProtectionTarget, Exclusion)
    assert restored.requested_price == Decimal("100.10")
    assert restored.targets[0].ticket == "T1"


def test_progress_events_reach_a_reconnecting_subscriber(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)

    class ProgressDesk(Desk):
        def execute(self, request):
            request["on_progress"]({"kind": "progress", "phase": "submitted", "accepted": 1, "exchange": "nado"})
            return super().execute(request)

    desk = ProgressDesk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        writer = SocketTradeClient(backend.socket_path, backend.token_path)
        watcher = SocketTradeClient(backend.socket_path, backend.token_path)
        writer.execute(apply_confirmation({"operation": "new_order", "exchange": "nado", "account": "main", "side": "buy", "operation_id": "op-live", "confirmed": True}))
        row = watcher.status("op-live")
        assert any(event.get("phase") == "submitted" and event.get("accepted") == 1 for event in row["events"])
        assert len(desk.calls) == 1
    finally:
        backend.stop()


def test_unconfirmed_write_is_rejected_and_not_executed(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    desk = Desk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        with pytest.raises(RuntimeError, match="confirmation required"):
            client.execute({"operation": "new_order", "exchange": "demo", "account": "a1", "operation_id": "op-no"})
        assert desk.calls == []
    finally:
        backend.stop()


def test_same_operation_id_with_a_different_payload_is_rejected(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    desk = Desk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        client.execute({"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "op-fp"})
        with pytest.raises(RuntimeError, match="payload conflict"):
            client.execute({"operation": "balance", "exchange": "demo", "account": "other", "operation_id": "op-fp"})
        assert len(desk.calls) == 1
    finally:
        backend.stop()


def test_legacy_write_is_blocked_while_backend_owns_execution(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)
    owner = tmp_path / "owner.json"
    monkeypatch.setenv("TRADE_EXECUTION_OWNER_FILE", str(owner))
    desk = Desk()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    backend.acquire_execution()
    try:
        from plugins.trade.tradedesk import TradeDesk
        legacy = TradeDesk()
        legacy._agents = {"demo": desk}
        legacy._loaded = True
        blocked = legacy.execute({"operation": "new_order", "exchange": "demo", "account": "a1"})
        allowed = legacy.execute({"operation": "balance", "exchange": "demo", "account": "a1"})
        assert blocked.success is False
        assert blocked.error.code == "EXECUTION_OWNED"
        assert allowed.success is True
        client = SocketTradeClient(backend.socket_path, backend.token_path)
        remote = client.execute(apply_confirmation({"operation": "new_order", "exchange": "demo", "account": "a1", "operation_id": "op-own", "confirmed": True}))
        assert remote.success is True
        assert len(desk.calls) == 2
    finally:
        backend.stop()


def test_invalid_owner_file_fails_closed(tmp_path, monkeypatch):
    owner = tmp_path / "owner.json"
    owner.write_text("{", encoding="utf-8")
    monkeypatch.setenv("TRADE_EXECUTION_OWNER_FILE", str(owner))
    from plugins.trade.tradedesk import TradeDesk
    desk = Desk()
    legacy = TradeDesk()
    legacy._agents = {"demo": desk}
    legacy._loaded = True
    blocked = legacy.execute({"operation": "new_order", "exchange": "demo", "account": "a1"})
    assert blocked.error.code == "EXECUTION_OWNER_INVALID"
    assert desk.calls == []


def test_corrupt_journal_blocks_ownership_release(tmp_path):
    journal = tmp_path / "operations.jsonl"
    journal.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="unfinished"):
        release_ownership(tmp_path)


def test_missing_socket_does_not_fall_back_to_local_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADE_BACKEND_SOCKET", str(tmp_path / "missing.sock"))
    monkeypatch.delenv("TRADE_BACKEND_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="no token"):
        frontend_client("telegram", perp=Desk())


def test_frontend_write_seams_mark_confirmation():
    from plugins.trade.summative_protection_exec import _write_once
    seen = {}

    class Recorder:
        def execute(self, request):
            seen.update(request)
            return CanonicalResponse(success=True, operation=request["operation"], exchange="nado", account="main")

    _write_once(Recorder(), {"operation": "set_tp", "exchange": "nado", "account": "main", "ticket": "T1"})
    assert seen["confirmed"] is True
    assert seen["ticket"] == "T1"


def test_two_frontends_share_the_backend_rate_counter(tmp_path, monkeypatch):
    _allow_local_socket(monkeypatch)

    class Limited(Desk):
        def __init__(self):
            super().__init__()
            self.weight = 0

        def execute(self, request):
            self.weight += 1
            return super().execute(request)

    desk = Limited()
    backend = TradeBackend(perp=desk, root=tmp_path)
    backend.start()
    try:
        one = SocketTradeClient(backend.socket_path, backend.token_path)
        two = SocketTradeClient(backend.socket_path, backend.token_path)
        one.execute({"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "r1"})
        two.execute({"operation": "balance", "exchange": "demo", "account": "a1", "operation_id": "r2"})
        assert desk.weight == 2
    finally:
        backend.stop()
