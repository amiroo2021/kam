"""Focused read-only tests for the Reya agent. No live writes."""
from __future__ import annotations

import importlib
from decimal import Decimal

import pytest

reya = importlib.import_module("plugins.trade.agents.x_reya_agent")


def test_agent_contract() -> None:
    assert reya.name == "reya"
    caps = set(reya.capabilities())
    for needed in (
        "balance", "positions_orders", "positions_management",
        "new_order", "ladder", "cancel_order_group",
        "close_position", "set_tp", "set_sl",
        "resolve_instrument", "list_instruments", "market_price",
    ):
        assert needed in caps


def test_discovers_configured_accounts() -> None:
    accounts = reya.list_accounts()
    assert "bitget" in accounts
    assert "metamask" in accounts


def test_public_is_owner_private_is_signer() -> None:
    creds = reya._credentials("bitget")
    assert creds is not None
    assert creds["owner"].startswith("0x")
    assert creds["signer"].startswith("0x")
    # Reya allows a distinct signer wallet.
    assert creds["owner"].lower() != creds["signer"].lower()


def test_display_symbol() -> None:
    assert reya._display_symbol("ETHRUSDPERP") == "ETH"
    assert reya._display_symbol("BTCRUSDPERP") == "BTC"


def test_missing_account() -> None:
    resp = reya.execute({"operation": "balance"})
    assert resp.success is False
    assert resp.error.code == "MISSING_ACCOUNT"


def test_unknown_operation() -> None:
    resp = reya.execute({"operation": "not_a_thing", "account": "bitget"})
    assert resp.success is False
    assert resp.error.code == "NOT_IMPLEMENTED"


def test_live_balance_bitget() -> None:
    resp = reya.execute({"operation": "balance", "account": "bitget"})
    assert resp.success, getattr(resp.error, "message", None)
    assert resp.balance is not None
    assert Decimal(resp.balance.value) >= 0
    assert resp.portfolio_summary is not None
    assert resp.portfolio_summary.unit in {"RUSD", "USDC", "USD"}


def test_live_balance_metamask() -> None:
    resp = reya.execute({"operation": "balance", "account": "metamask"})
    assert resp.success, getattr(resp.error, "message", None)
    assert resp.balance is not None


def test_live_positions_orders() -> None:
    resp = reya.execute({"operation": "positions_orders", "account": "bitget"})
    assert resp.success, getattr(resp.error, "message", None)
    assert resp.positions is not None
    assert resp.order_groups is not None


def test_live_resolve_eth() -> None:
    resp = reya.execute({"operation": "resolve_instrument", "account": "bitget", "symbol": "ETH"})
    assert resp.success, getattr(resp.error, "message", None)
    assert resp.instrument is not None
    assert resp.instrument.native_symbol == "ETHRUSDPERP"
    assert resp.instrument.price_increment
    assert resp.instrument.size_increment


def test_live_market_price() -> None:
    resp = reya.execute({"operation": "market_price", "account": "bitget", "symbol": "BTC"})
    assert resp.success, getattr(resp.error, "message", None)
    assert resp.market_price is not None
    assert Decimal(resp.market_price.mark_price or "0") > 0


def test_live_list_instruments() -> None:
    resp = reya.execute({"operation": "list_instruments", "account": "bitget"})
    assert resp.success, getattr(resp.error, "message", None)
    assert (resp.data or {}).get("count", 0) >= 1


def test_tradedesk_discovers_reya() -> None:
    from plugins.trade.tradedesk import TradeDesk
    desk = TradeDesk()
    assert "reya" in desk.list_exchanges()
    assert "bitget" in desk.list_accounts("reya")


def test_order_details_matches_official_golden_vectors() -> None:
    from eth_abi import encode
    from eth_utils import keccak

    def digest(order: dict) -> str:
        inner = ",".join(f"{m['type']} {m['name']}" for m in reya._ORDER_DETAILS_TYPE)
        typehash = keccak(text=f"OrderDetails({inner})")
        types = ["bytes32"] + [m["type"] for m in reya._ORDER_DETAILS_TYPE]
        values = [typehash] + [order[m["name"]] for m in reya._ORDER_DETAILS_TYPE]
        return "0x" + keccak(encode(types, values)).hex()

    canonical = {
        "accountId": 1, "marketId": 2, "exchangeId": 3, "orderType": 0,
        "quantity": 2 * 10**18, "limitPrice": 1000 * 10**18, "triggerPrice": 0,
        "timeInForce": 0, "clientOrderId": 77, "reduceOnly": False, "postOnly": False,
        "expiresAfter": 0, "signer": "0x000000000000000000000000000000000000bEEF", "nonce": 100,
    }
    assert digest(canonical) == "0xafd76928ba06e123f0d14a403d91fdc8a4f653c55bae7282db60b5f0acdde258"
    sentinel = reya.FULL_POSITION_STOP_SENTINEL
    sl = {
        "accountId": 4021, "marketId": 3, "exchangeId": 1, "orderType": 1,
        "quantity": -sentinel, "limitPrice": 1850 * 10**18, "triggerPrice": 1900 * 10**18,
        "timeInForce": 1, "clientOrderId": 90210, "reduceOnly": False, "postOnly": False,
        "expiresAfter": 0, "signer": "0x00000000000000000000000000000000000A11CE", "nonce": 1700000001,
    }
    assert digest(sl) == "0xd4c9a1c315228591d9d83e5ae5398320b0e9dfbe48600bb1490fd808e6978d40"


def test_sign_typed_data_matches_eth_account_sdk_api() -> None:
    from eth_account import Account
    pk = "0x" + "11" * 32
    acct = Account.from_key(pk)
    types = {
        "Order": [
            {"name": "verifyingChainId", "type": "uint256"},
            {"name": "deadline", "type": "uint256"},
            {"name": "order", "type": "OrderDetails"},
        ],
        "OrderDetails": reya._ORDER_DETAILS_TYPE,
    }
    message = {
        "verifyingChainId": reya.CHAIN_ID,
        "deadline": 2000000000,
        "order": {
            "accountId": 1, "marketId": 1, "exchangeId": reya.DEX_ID, "orderType": 0,
            "quantity": 10**18, "limitPrice": 1000 * 10**18, "triggerPrice": 0,
            "timeInForce": 0, "clientOrderId": 0, "reduceOnly": False, "postOnly": False,
            "expiresAfter": 0, "signer": acct.address, "nonce": 123,
        },
    }
    sdk = Account.sign_typed_data(pk, reya._domain(), types, message).signature.hex()
    if not sdk.startswith("0x"):
        sdk = "0x" + sdk
    assert reya._sign_typed(pk, types, message).lower() == sdk.lower()


def test_reduce_only_only_on_ioc(monkeypatch) -> None:
    calls = []

    def fake_post(path, payload):
        calls.append(payload)
        return {"orderId": "1"}

    monkeypatch.setattr(reya, "_post", fake_post)
    monkeypatch.setattr(reya, "_perp_account_id", lambda creds: 123304)
    creds = reya._credentials("bitget")
    with pytest.raises(ValueError, match="reduce_only"):
        reya._create_limit(
            creds, symbol="ETHRUSDPERP", market_id=1, account_id=123304,
            is_buy=False, qty=Decimal("0.01"), limit_px=Decimal("1600"),
            tif="GTC", reduce_only=True,
        )
    reya._create_limit(
        creds, symbol="ETHRUSDPERP", market_id=1, account_id=123304,
        is_buy=False, qty=Decimal("0.01"), limit_px=Decimal("1600"),
        tif="IOC", reduce_only=True,
    )
    assert calls[0]["timeInForce"] == "IOC"
    assert calls[0]["reduceOnly"] is True
    assert calls[0]["orderType"] == "LIMIT"


def test_trigger_signs_full_position_sentinel() -> None:
    creds = {"signer": "0x000000000000000000000000000000000000bEEF", "private_key": "0x" + "11" * 32}
    sig = reya._sign_order(
        creds, account_id=1, market_id=1, order_type=reya._OT_SL, is_buy=False,
        qty=Decimal("0"), limit_price=Decimal("1850"), trigger_price=Decimal("1900"),
        time_in_force=reya._TIF_IOC, reduce_only=False, post_only=False,
        expires_after=0, nonce=1, deadline=2000000000,
    )
    assert sig.startswith("0x") and len(sig) == 132


def test_cancel_payload_types_match_sdk(monkeypatch) -> None:
    captured = {}

    def fake_post(path, payload):
        captured["path"] = path
        captured["payload"] = payload
        return {"ok": True}

    monkeypatch.setattr(reya, "_post", fake_post)
    creds = reya._credentials("bitget")
    reya._cancel_one(creds, symbol="ETHRUSDPERP", market_id=1, account_id=123304, order_id="99")
    assert captured["path"] == "/cancelOrder"
    p = captured["payload"]
    assert p["accountId"] == 123304
    assert p["orderId"] == "99"
    assert "signature" in p and p["signature"].startswith("0x")
    assert "nonce" in p and "deadline" in p


def test_live_balance_maps_free_collateral() -> None:
    resp = reya.execute({"operation": "balance", "account": "metamask"})
    assert resp.success
    data = resp.data or {}
    assert data.get("real_balance")
    assert data.get("free_collateral")
    # freeCollateral is available margin, not withdrawable — wizard shows —.
    assert resp.portfolio_summary.withdrawable == ""
    assert resp.portfolio_summary.margin_used
    assert resp.portfolio_summary.account_value
    assert resp.portfolio_summary.total_position_value == ""


def test_position_side_a_is_short_b_is_long() -> None:
    assert reya._position_is_long({"qty": "5.7", "side": "A"}) is False
    assert reya._position_is_long({"qty": "1", "side": "B"}) is True
    assert reya._position_is_long({"qty": "-2"}) is False
    assert reya._position_is_long({"qty": "2"}) is True


def test_hype_entry_rounds_to_tick() -> None:
    tick = Decimal("0.001")
    assert reya._display_entry_price("67.224923076923076923", tick) == "67.225"
    assert reya._display_entry_price("67.347157894736842105", tick) == "67.347"


def test_positions_orders_short_hype_and_long_btc(monkeypatch) -> None:
    rows = [
        {"symbol": "HYPERUSDPERP", "qty": "5.7", "side": "A",
         "avgEntryPrice": "67.347157894736842105"},
        {"symbol": "BTCRUSDPERP", "qty": "1", "side": "B", "avgEntryPrice": "59300.1234"},
    ]
    monkeypatch.setattr(reya, "_get", lambda path: rows if "positions" in path else [])
    monkeypatch.setattr(reya, "_open_order_rows", lambda _c: [])
    monkeypatch.setattr(reya, "_resolve_market", lambda s: {
        "symbol": "HYPERUSDPERP" if "HYPE" in str(s).upper() else "BTCRUSDPERP",
        "tickSize": "0.001" if "HYPE" in str(s).upper() else "1",
        "qtyStepSize": "0.1", "minOrderQty": "1",
    })
    resp = reya.execute({"operation": "positions_orders", "account": "bitget"})
    assert resp.success
    by = {p.symbol: p for p in resp.positions}
    assert by["HYPE"].side == "short"
    assert by["HYPE"].entry_price == "67.347"
    assert by["BTC"].side == "long"
    from plugins.trade.wizard import _direction_emoji
    assert _direction_emoji(by["HYPE"].side) == "🔴"
    assert _direction_emoji(by["BTC"].side) == "🔵"


def test_close_and_tp_use_side_not_unsigned_qty(monkeypatch) -> None:
    captured = {}
    short = {"symbol": "HYPERUSDPERP", "qty": "5.7", "side": "A", "avgEntryPrice": "67.35"}
    monkeypatch.setattr(reya, "_resolve_market", lambda _s: {
        "symbol": "HYPERUSDPERP", "marketId": 43, "tickSize": "0.001",
        "qtyStepSize": "0.1", "minOrderQty": "1", "markPrice": "67.3",
    })
    monkeypatch.setattr(reya, "_perp_account_id", lambda _c: 123304)
    monkeypatch.setattr(reya, "_get", lambda path: [short] if "positions" in path else [])
    monkeypatch.setattr(reya, "_as_rows", lambda payload: payload if isinstance(payload, list) else [])
    def create_limit(creds, **kw):
        captured.update(kw)
        return {"orderId": "9"}
    monkeypatch.setattr(reya, "_create_limit", create_limit)
    monkeypatch.setattr(reya, "_create_trigger", lambda *a, **k: captured.update(k) or {"orderId": "8"})
    close = reya.execute({"operation": "close_position", "account": "bitget", "symbol": "HYPE"})
    assert close.success
    assert captured.get("is_buy") is True  # buy to cover short
    captured.clear()
    # set_tp uses _create_trigger via _set_trigger; patch that inner create
    monkeypatch.setattr(reya, "_open_order_rows", lambda _c: [])
    monkeypatch.setattr(reya, "_cancel_one", lambda *a, **k: None)
    # Re-bind create used by trigger
    trig = {}
    def fake_trigger(*args, **kw):
        trig.update(kw)
        return {"orderId": "7"}
    monkeypatch.setattr(reya, "_create_trigger", fake_trigger)
    tp = reya.execute({"operation": "set_tp", "account": "bitget", "symbol": "HYPE", "price": "60"})
    assert tp.success
    assert trig.get("is_buy") is True


def test_unrealized_pnl_long_short_pos_neg() -> None:
    from plugins.trade.wizard import _pnl_format
    m = {"markPrice": "70"}
    long_win = reya._position_unrealized_pnl(
        {"avgEntryPrice": "60"}, m, Decimal("2"), True)
    long_lose = reya._position_unrealized_pnl(
        {"avgEntryPrice": "80"}, m, Decimal("2"), True)
    short_win = reya._position_unrealized_pnl(
        {"avgEntryPrice": "80"}, m, Decimal("2"), False)
    short_lose = reya._position_unrealized_pnl(
        {"avgEntryPrice": "60"}, m, Decimal("2"), False)
    assert Decimal(long_win) == Decimal("20")
    assert Decimal(long_lose) == Decimal("-20")
    assert Decimal(short_win) == Decimal("20")
    assert Decimal(short_lose) == Decimal("-20")
    assert _pnl_format(long_win).startswith("+")
    assert _pnl_format(long_lose).startswith("-")
    assert reya._position_unrealized_pnl({"avgEntryPrice": "60"}, {}, Decimal("1"), True) is None
    assert _pnl_format("") == "—"
    assert _pnl_format(None) == "—"
    # API field wins if present
    assert reya._position_unrealized_pnl(
        {"unrealizedPnl": "3.5", "avgEntryPrice": "60"}, m, Decimal("2"), True) == "3.5"


def test_positions_orders_computes_short_hype_pnl(monkeypatch) -> None:
    rows = [{"symbol": "HYPERUSDPERP", "qty": "13.3", "side": "A",
             "avgEntryPrice": "67.74544360902255639"}]
    monkeypatch.setattr(reya, "_get", lambda path: rows if "positions" in path else [])
    monkeypatch.setattr(reya, "_open_order_rows", lambda _c: [])
    monkeypatch.setattr(reya, "_resolve_market", lambda s: {
        "symbol": "HYPERUSDPERP", "tickSize": "0.001", "markPrice": "67.3",
        "qtyStepSize": "0.1", "minOrderQty": "1",
    })
    resp = reya.execute({"operation": "positions_orders", "account": "bitget"})
    assert resp.success
    p = resp.positions[0]
    assert p.side == "short"
    assert p.pnl != "0"
    assert Decimal(p.pnl) > 0  # entry 67.745 > mark 67.3
    from plugins.trade.wizard import _pnl_format
    assert _pnl_format(p.pnl).startswith("+")


def test_order_side_b_is_buy_a_is_sell() -> None:
    from plugins.trade.wizard import _direction_emoji
    buy = {"side": "B", "isBuy": None, "symbol": "BTCRUSDPERP", "qty": "1", "limitPx": "58700", "orderType": "LIMIT", "orderId": "1"}
    sell = {"side": "A", "isBuy": None, "symbol": "BTCRUSDPERP", "qty": "1", "limitPx": "65000", "orderType": "LIMIT", "orderId": "2"}
    assert reya._order_is_buy(buy) is True
    assert reya._order_is_buy(sell) is False
    assert _direction_emoji("buy") == "🔵"
    assert _direction_emoji("sell") == "🔴"
    # Positions still use A/B independently
    assert reya._position_is_long({"qty": "5.7", "side": "A"}) is False


def test_mixed_buy_sell_same_market_group_separately(monkeypatch) -> None:
    from plugins.trade.wizard import _direction_emoji, TradeWizard
    rows = [
        {"orderId": "1", "symbol": "BTCRUSDPERP", "side": "B", "isBuy": None, "qty": "1", "limitPx": "58000", "orderType": "LIMIT"},
        {"orderId": "2", "symbol": "BTCRUSDPERP", "side": "B", "isBuy": None, "qty": "1", "limitPx": "58400", "orderType": "LIMIT"},
        {"orderId": "3", "symbol": "BTCRUSDPERP", "side": "A", "isBuy": None, "qty": "1", "limitPx": "65000", "orderType": "LIMIT"},
        {"orderId": "4", "symbol": "HYPERUSDPERP", "side": "A", "isBuy": None, "qty": "3", "limitPx": "69.1", "orderType": "LIMIT"},
    ]
    monkeypatch.setattr(reya, "_get", lambda path: [] if "positions" in path else rows)
    monkeypatch.setattr(reya, "_open_order_rows", lambda _c: rows)
    monkeypatch.setattr(reya, "_resolve_market", lambda s: {"symbol": "BTCRUSDPERP", "tickSize": "1"})
    pos = reya.execute({"operation": "positions_orders", "account": "metamask"})
    assert pos.success
    groups = {(g.symbol, g.side): g for g in pos.order_groups}
    assert ("BTC", "buy") in groups and ("BTC", "sell") in groups
    assert groups[("BTC", "buy")].order_count == 2
    assert groups[("BTC", "sell")].order_count == 1
    assert groups[("HYPE", "sell")].order_count == 1
    assert _direction_emoji(groups[("BTC", "buy")].side) == "🔵"
    assert _direction_emoji(groups[("BTC", "sell")].side) == "🔴"

    class _Desk:
        def execute(self, request):
            return pos
        def list_exchanges(self):
            return ["reya"]
        def list_accounts(self, exchange):
            return ["metamask"]
        def capabilities(self, exchange=None):
            return reya.capabilities()
    wiz = TradeWizard(tradedesk=_Desk())  # type: ignore[arg-type]
    key = ("tg", 9)
    st = wiz._state_for(key)
    st.exchange, st.account = "reya", "metamask"
    screen = wiz._render_cancel_orders(key, refresh=True)
    text = screen.text
    assert "Open orders: 4" in text
    cbs = [b.get("callback_data") or "" for row in screen.buttons for b in row]
    assert any("cancel_group:" in c and "buy" in c for c in cbs)
    assert any("cancel_group:" in c and "sell" in c for c in cbs)

