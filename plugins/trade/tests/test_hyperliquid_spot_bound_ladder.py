"""Exercise the displayed, registered and submitted ladder without a signer or network."""
import re
from decimal import Decimal
from importlib import metadata
from unittest.mock import Mock

import msgpack
import pytest
from hyperliquid import exchange as sdk
from hyperliquid.utils import signing

from plugins.trade import execution_owner
from plugins.trade.agents import x_hyperliquid_spot_agent as spot
from plugins.trade.agents import x_hyperliquid_spot_ladder as ladder
from plugins.trade.spotdesk import SpotDesk
from plugins.trade.tests.test_hyperliquid_spot_agent import ALIAS_META
from plugins.trade.tradespot_wizard import TradeSpotWizard


@pytest.mark.parametrize("drift", [None, "normalize", "wire", "mapping", "serializer", "action", "unsupported", "version", "post_helper"])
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

    # Real Info, map, serializer and action builder; no wallet or network.
    client = sdk.Exchange(wallet=None, meta={"universe": []}, spot_meta=ALIAS_META)
    signer = Mock(return_value="fixture-signature")
    monkeypatch.setattr(sdk, "sign_l1_action", signer)
    monkeypatch.setattr(sdk, "get_timestamp_ms", lambda: 12345)
    client.expires_after = 23456
    client.vault_address = "fixture-vault"

    def capture(path, payload):
        assert path == "/exchange"
        assert payload == dict(action=signer.call_args.args[1], signature="fixture-signature",
                               nonce=12345, vaultAddress="fixture-vault", expiresAfter=23456)
        orders = payload["action"]["orders"]
        batches.append(orders)
        return {"response": {"data": {"statuses": [{"resting": {"oid": i}} for i in range(len(orders))]}}}

    monkeypatch.setattr(client, "post", capture)
    monkeypatch.setattr(ladder, "_build_exchange_client", lambda _: (client, None, None))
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
    elif drift == "mapping":
        client.info.coin_to_asset["@156"] = 10157
    elif drift == "serializer":
        serialize = sdk.order_request_to_order_wire
        def corrupt(order, asset):
            row = serialize(order, asset)
            if order["limit_px"] >= 80:
                row["p"] = "58.967"
            return row
        monkeypatch.setattr(sdk, "order_request_to_order_wire", corrupt)
    elif drift == "action":
        build = sdk.order_wires_to_order_action
        def corrupt_action(wires, *args):
            action = build(wires, *args)
            if len(wires) == 1:  # first batch is clean; second is not
                action["orders"][0]["r"] = True
            return action
        monkeypatch.setattr(sdk, "order_wires_to_order_action", corrupt_action)
    elif drift == "unsupported":
        monkeypatch.setattr(client, "info", None)
    elif drift == "post_helper":
        monkeypatch.setattr(client, "_post_action", None)
    elif drift == "version":
        monkeypatch.setattr(metadata, "version", lambda _: "0.25.0")
    result = wizard.handle_callback(key, preview.buttons[0][0]["callback_data"])
    if drift:
        assert batches == [], result.text
        signer.assert_not_called()
        assert not list((tmp_path / "cache/tradespot").rglob("*.json"))
        assert "preview" in result.text.lower(), result.text
        return
    displayed = [(Decimal(p), Decimal(q), Decimal(n)) for p, q, n in re.findall(
        r"  ([\d.]+) USDC × ([\d.]+) \w+ = ([\d.]+) USDC", preview.text)]
    actual = [(Decimal(o["p"]), Decimal(o["s"])) for batch in batches for o in batch]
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
    expected_orders = [dict(a=10156, b=False, p=c["price"], s="7", r=False, t={"limit": {"tif": "Gtc"}},
                            c=c["client_order_id"]) for c in record["children"]]
    signer.assert_called_once_with(None, {"type": "order", "orders": expected_orders, "grouping": "na"},
                                   "fixture-vault", 12345, 23456, True)


@pytest.mark.parametrize("base_url,vault,expiry", [
    (sdk.MAINNET_API_URL, "fixture-vault", 23456), ("https://fixture.invalid", None, None),
])
def test_checked_batches_match_stock_bulk_orders_bytes_and_call_sequence(tmp_path, monkeypatch, base_url, vault, expiry):
    # Deliberately intercept *the SDK's own* nonce, signature and POST. No key,
    # fake API client, live metadata lookup or actual signing in either run.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    client = sdk.Exchange(wallet=None, base_url=base_url, meta={"universe": []}, spot_meta=ALIAS_META)
    client.vault_address, client.expires_after = vault, expiry
    monkeypatch.setattr(ladder, "_build_exchange_client", lambda _: (client, None, None))
    monkeypatch.setattr(ladder, "_lookup_credentials", lambda _: ("fixture", None))
    monkeypatch.setattr(ladder, "_fetch_spot_balances", lambda _: [dict(coin="USDC", total="3000")])
    monkeypatch.setattr(spot, "_fetch_spot_meta", lambda: ALIAS_META)
    children = [dict(symbol="@156", side="BUY", price=str(60 + i), quantity="1.25", client_order_id=str(i))
                for i in range(21)]
    exec_id = "abcd0123abcd0123"
    expected_requests = [dict(coin="@156", is_buy=True, sz=1.25, limit_px=float(c["price"]),
                              order_type={"limit": {"tif": "Gtc"}}, reduce_only=False,
                              cloid=sdk.Cloid.from_str(ladder._ladder_new_client_order_id(exec_id, i)))
                         for i, c in enumerate(children)]
    post_action = client._post_action

    def trace(stock):
        events, signed = [], []
        nonces = iter([12345, 12346])
        def nonce():
            events.append(("nonce",))
            return next(nonces)
        def sign(wallet, action, vault_address, timestamp, expires_after, is_mainnet):
            signed.append(action)
            events.append(("sign", wallet, msgpack.packb(action), vault_address, timestamp, expires_after, is_mainnet))
            return "fixture-signature"
        def capture_action(action, signature, timestamp):
            assert signed[-1] is action
            events.append(("post_action", msgpack.packb(action), signature, timestamp))
            return post_action(action, signature, timestamp)
        def post(path, payload):
            assert signed[-1] is payload["action"]
            events.append(("post", path, msgpack.packb(payload)))
            return {"response": {"data": {"statuses": [{"resting": {"oid": i}} for i, _ in
                                                        enumerate(payload["action"]["orders"])]}}}
        monkeypatch.setattr(sdk, "get_timestamp_ms", nonce)
        monkeypatch.setattr(sdk, "sign_l1_action", sign)
        monkeypatch.setattr(client, "_post_action", capture_action)
        monkeypatch.setattr(client, "post", post)
        if stock:
            for batch in (expected_requests[:20], expected_requests[20:]):
                client.bulk_orders(batch)
        else:
            # A second SDK transformation would change the approved price.
            # Mutate the builder's retained result after PREPARED as well: only
            # the checked bytes, not this mutable object, may reach the signer.
            original = sdk.order_wires_to_order_action
            actions, converted, mutated = [], set(), []
            def build(wires, builder, grouping):
                action = original(wires, builder, grouping)
                for row in action["orders"]:
                    if row["c"] in converted:
                        row["p"] = "58.967"
                    converted.add(row["c"])
                actions.append(action)
                return action
            def progress(event):
                if event["status"] == "submitting":
                    for action in actions:
                        action["orders"][0]["a"] = 10157
                        mutated.append(action)
            monkeypatch.setattr(sdk, "order_wires_to_order_action", build)
            response = spot.execute(dict(operation="ladder", account="A1", children=children,
                                         execution_id=exec_id, on_progress=progress))
            assert response.success and response.data["accepted_count"] == 21, response
            assert len(actions) == len(mutated) == 2
        assert [len(a["orders"]) for a in signed] == [20, 1]
        assert all(a["grouping"] == "na" and a["type"] == "order" for a in signed)
        return events

    stock_events = trace(stock=True)
    assert [e[0] for e in stock_events] == ["nonce", "sign", "post_action", "post"] * 2
    assert trace(stock=False) == stock_events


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
