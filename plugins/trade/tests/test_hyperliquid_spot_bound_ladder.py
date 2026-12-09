"""Exercise the displayed, registered and submitted ladder without a signer or network."""
import re
from decimal import Decimal
from types import SimpleNamespace

import pytest
from hyperliquid.utils import signing

from plugins.trade import execution_owner
from plugins.trade.agents import x_hyperliquid_spot_agent as spot
from plugins.trade.agents import x_hyperliquid_spot_ladder as ladder
from plugins.trade.spotdesk import SpotDesk
from plugins.trade.tests.test_hyperliquid_spot_agent import ALIAS_META
from plugins.trade.tradespot_wizard import TradeSpotWizard


@pytest.mark.parametrize("drift", [None, "normalize", "wire"])
def test_displayed_children_match_sdk_or_no_bulk(tmp_path, monkeypatch, drift):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(execution_owner, "owner_path", lambda: tmp_path / "state/owner.json")
    execution_owner.initialize_legacy(tmp_path / "state")
    desk = SpotDesk()
    desk._loaded, desk._agents = True, {"hyperliquid": spot}
    registered, batches = [], []
    monkeypatch.setattr(desk, "register_preview", registered.append, raising=False)
    monkeypatch.setattr(spot, "_fetch_spot_meta", lambda: ALIAS_META)
    for module in (spot, ladder):
        monkeypatch.setattr(module, "_lookup_credentials", lambda _: ("fixture", None))
        monkeypatch.setattr(module, "_fetch_spot_balances", lambda _: [dict(coin="USOL", total="100", hold="0")])

    def bulk(orders):
        batches.append(orders)
        return {"response": {"data": {"statuses": [{"resting": {"oid": i}} for i in range(len(orders))]}}}

    monkeypatch.setattr(ladder, "_build_exchange_client", lambda _: (SimpleNamespace(bulk_orders=bulk), None, None))
    wizard = TradeSpotWizard(spotdesk=desk)
    key = ("spot",)
    state = wizard._state_for(key)
    state.state, state.exchange, state.account = "ladder_distribution", "hyperliquid", "A1"
    state.selected_instrument = {"symbol": "@156"}
    state.ladder_side, state.ladder_total_qty = "SELL", "21"
    state.ladder_start_price, state.ladder_end_price = "58.96551", "80.12345"
    state.ladder_order_count = 21 if drift else 3
    preview = wizard.handle_callback(key, "distribution:uniform")
    assert len(registered) == 1, preview.text
    bound = registered[0]["children"]
    # Drift only on the final child AFTER confirmation-time planning. A
    # per-batch guard is too late: batch one must never reach bulk_orders.
    if drift == "normalize":
        resolve = ladder._market
        normalize = ladder._normalize_spot_price
        def market(*args):
            monkeypatch.setattr(ladder, "_normalize_spot_price", lambda p, step:
                                normalize(p, step) + (1 if p >= Decimal("80.12") else 0))
            return resolve(*args)
        monkeypatch.setattr(ladder, "_market", market)
    elif drift == "wire":
        encode = signing.float_to_wire
        monkeypatch.setattr(signing, "float_to_wire", lambda n: "81" if n >= 80 else encode(n))
    result = wizard.handle_callback(key, preview.buttons[0][0]["callback_data"])
    if drift:
        assert batches == [], result.text
        assert "preview" in result.text.lower(), result.text
        return
    displayed = [(Decimal(p), Decimal(q), Decimal(n)) for p, q, n in re.findall(
        r"  ([\d.]+) USDC × ([\d.]+) \w+ = ([\d.]+) USDC", preview.text)]
    actual = [(Decimal(str(o["limit_px"])), Decimal(str(o["sz"]))) for batch in batches for o in batch]
    assert len(actual) == len(displayed) == 3, result.text
    assert [(p, q) for p, q, _ in displayed] == actual
    assert actual == [(Decimal(c["price"]), Decimal(c["quantity"])) for c in bound]
    assert actual[0][0] == Decimal("58.966")
    assert "Price Range: 80.123 → 58.966 USDC" in preview.text
    assert "58.96551" not in preview.text
    assert all(n == p * q for p, q, n in displayed)
    record = ladder._ladder_load_record("A1", state.ladder_execution_id)
    assert [(Decimal(c["price"]), Decimal(c["quantity"])) for c in record["children"]] == actual
    vwap = sum(n for _, _, n in displayed) / sum(q for _, q in actual)
    assert Decimal(re.search(r"VWAP: ([\d.]+)", preview.text)[1]) == vwap
    assert all(o["coin"] == "@156" and not o["is_buy"] for batch in batches for o in batch)


def test_canonical_ladder_cannot_repair_a_raw_child_without_an_execution_id(monkeypatch):
    # The agent entry point also accepts registered calls without a wizard
    # execution_id. Its FINAL children must not depend on transport markers.
    monkeypatch.setattr(ladder, "_lookup_credentials", lambda _: ("fixture", None))
    monkeypatch.setattr(ladder, "_market", lambda *_: {"size_step": ".001", "price_tick": ".00001"})
    reached_balance = []
    monkeypatch.setattr(ladder, "_fetch_spot_balances", lambda _: reached_balance.append(True))
    response = spot.execute(dict(operation="ladder", account="A1", children=[dict(
        symbol="@156", side="SELL", price="58.96551", quantity="1", client_order_id="fixture")]))
    assert response.error.code == "LADDER_PREVIEW_CHANGED"
    assert not reached_balance


@pytest.mark.parametrize("side,start,end,count,minimum,total,reason", [
    ("BUY", "58.96551", "58", 1, "10", "58.96551", "quote budget"),
    ("SELL", "58.96549", "59", 1, "58.96549", "1", "venue minimum"),
    ("SELL", "58.96551", "58.96552", 2, "10", "2", "prices coincide"),
])
def test_normalization_cannot_invalidate_ladder_constraints(side, start, end, count, minimum, total, reason):
    request = dict(account="A1", side=side, start_price=start, end_price=end, order_count=count,
                   distribution="uniform", instrument=dict(size_step=".001", price_tick=".00001", min_notional=minimum))
    request["total_quote_budget" if side == "BUY" else "total_volume"] = total
    response = ladder.plan_ladder(request)
    assert not response.success
    assert reason in response.error.message
