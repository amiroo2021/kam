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
