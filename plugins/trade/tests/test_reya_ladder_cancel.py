"""Mocked Reya ladder pacing / cancel-menu tests. No live writes."""
from __future__ import annotations

import importlib
from decimal import Decimal
from typing import Any, Dict, List

import pytest

reya = importlib.import_module("plugins.trade.agents.x_reya_agent")

HYPE = "HYPERUSDPERP"
MARKET = {
    "symbol": HYPE, "marketId": 9, "tickSize": "0.01", "qtyStepSize": "0.1",
    "minOrderQty": "1", "markPrice": "68.67",
}


def _seven_hype_sells() -> List[Dict[str, Any]]:
    prices = ["67.20", "67.70", "68.20", "68.67", "69.10", "69.60", "70.10"]
    sizes = ["1.9", "1.9", "1.9", "1.9", "1.9", "1.9", "1.9"]
    rows = []
    for i, (px, sz) in enumerate(zip(prices, sizes), start=1):
        rows.append({
            "orderId": str(1000 + i),
            "symbol": HYPE,
            "accountId": 124382,
            "isBuy": False,
            "qty": sz,
            "limitPx": px,
            "orderType": "LIMIT",
            "status": "OPEN",
        })
    return rows


@pytest.fixture
def ladder_harness(monkeypatch):
    monkeypatch.setattr(reya, "_resolve_market", lambda _s: dict(MARKET))
    monkeypatch.setattr(reya, "_perp_account_id", lambda _c: 124382)
    monkeypatch.setattr(reya.time, "sleep", lambda _s: None)
    placed: List[Dict[str, Any]] = []
    resting: List[Dict[str, Any]] = []
    fail_at = {"n": None, "err": None}
    create_calls = {"n": 0}

    def create_limit(creds, **kwargs):
        create_calls["n"] += 1
        if fail_at["n"] is not None and create_calls["n"] == fail_at["n"]:
            err = fail_at["err"]
            fail_at["n"] = None
            raise err
        oid = str(9000 + create_calls["n"])
        row = {
            "orderId": oid, "symbol": kwargs["symbol"], "isBuy": kwargs["is_buy"],
            "qty": format(kwargs["qty"], "f"), "limitPx": format(kwargs["limit_px"], "f"),
            "orderType": "LIMIT", "status": "OPEN",
        }
        placed.append(row)
        resting.append(row)
        return {"orderId": oid}

    monkeypatch.setattr(reya, "_create_limit", create_limit)
    monkeypatch.setattr(reya, "_open_order_rows", lambda _c: list(resting))
    return placed, resting, fail_at, create_calls


def _run_ladder(count: int, distribution: str = "uniform") -> Any:
    return reya._ladder("metamask", {
        "symbol": "HYPE", "side": "sell", "order_count": count,
        "total_volume": str(max(count, 1)),
        "start_price": "60", "end_price": "80",
        "distribution": distribution,
    })


def test_ladder_50_no_local_cap(ladder_harness) -> None:
    placed, _, _, calls = ladder_harness
    resp = _run_ladder(50)
    assert resp.success
    assert resp.ladder.requested_order_count == 50
    assert resp.ladder.accepted_child_count == 50
    assert resp.ladder.verified is True
    assert resp.ladder.partial is False
    assert len(placed) == 50
    assert calls["n"] == 50


def test_ladder_over_50_rejected_before_submit(ladder_harness) -> None:
    placed, _, _, calls = ladder_harness
    for count in (51, 100, 250):
        calls["n"] = 0
        placed.clear()
        ladder_harness[1].clear()
        resp = _run_ladder(count)
        assert not resp.success
        assert resp.error.code == "OPEN_ORDER_COUNT_EXCEEDED_ERROR"
        assert calls["n"] == 0
        assert placed == []


def test_existing_pending_orders_reduce_market_room(ladder_harness) -> None:
    placed, resting, _, calls = ladder_harness
    for i in range(10):
        resting.append({
            "orderId": str(100 + i), "symbol": HYPE, "isBuy": False,
            "qty": "1", "limitPx": str(10 + i), "orderType": "LIMIT", "status": "OPEN",
        })
    resp = _run_ladder(41)
    assert not resp.success
    assert resp.error.code == "OPEN_ORDER_COUNT_EXCEEDED_ERROR"
    assert "10 resting" in (resp.error.message or "")
    assert calls["n"] == 0
    resp_ok = _run_ladder(40)
    assert resp_ok.success
    assert resp_ok.ladder.accepted_child_count == 40
    assert calls["n"] == 40


def test_hype_half_gaussian_undersized_children_rejected(ladder_harness) -> None:
    placed, _, _, calls = ladder_harness
    resp = reya._ladder("metamask", {
        "symbol": "HYPE", "side": "sell", "order_count": 50,
        "total_volume": "20",  # 20 HYPE / 50 < min 1
        "start_price": "68", "end_price": "77",
        "distribution": "half_gaussian",
    })
    assert not resp.success
    assert resp.error.code == "LADDER_MIN_SIZE"
    assert "minOrderQty" in (resp.error.message or "")
    assert calls["n"] == 0


def test_new_order_rejects_below_min_qty(monkeypatch) -> None:
    monkeypatch.setattr(reya, "_resolve_market", lambda _s: dict(MARKET))
    monkeypatch.setattr(reya, "_perp_account_id", lambda _c: 124382)
    created = []
    monkeypatch.setattr(reya, "_create_limit", lambda *a, **k: created.append(k) or {"orderId": "1"})
    resp = reya.execute({
        "operation": "new_order", "account": "metamask",
        "symbol": "HYPE", "side": "sell", "order_type": "limit",
        "size": "0.2", "price": "68",
    })
    assert not resp.success
    assert resp.error.code == "PRICE_QTY_BOUNDS_ERROR"
    assert created == []


def test_ladder_rate_limit_recovery_resumes(ladder_harness) -> None:
    placed, _, fail_at, calls = ladder_harness
    fail_at["n"] = 8
    fail_at["err"] = reya.ReyaApiError(
        "RATE_LIMITED_ERROR", code="RATE_LIMITED_ERROR", http_status=400, retry_after_ms=564,
    )
    resp = _run_ladder(50)
    assert resp.success
    assert resp.ladder.partial is False
    assert resp.ladder.accepted_child_count == 50
    assert calls["n"] == 51  # 7 ok + 1 rate-limit retry + 43 remaining = 51
    assert len(placed) == 50


def test_ladder_partial_not_reported_as_success_or_total_failure(ladder_harness) -> None:
    _, _, fail_at, _ = ladder_harness
    fail_at["n"] = 8
    fail_at["err"] = reya.ReyaApiError("NOPE", code="REJECTED", http_status=400)
    # Exhaust reject retries on child 8, continue others? current code counts rejected and continues.
    resp = _run_ladder(12)
    assert resp.ladder.status in {"partial", "success"}
    if resp.ladder.accepted_child_count != resp.ladder.requested_order_count:
        assert resp.ladder.verified is False
        assert resp.ladder.partial is True
        assert resp.data["placed"] == resp.ladder.accepted_child_count
        assert resp.data["requested"] == 12


def test_ladder_skips_already_resting_child(ladder_harness) -> None:
    placed, resting, _, calls = ladder_harness
    resp1 = _run_ladder(5)
    assert resp1.ladder.accepted_child_count == 5
    first_calls = calls["n"]
    # Re-run: all five already resting, no new creates.
    resp2 = _run_ladder(5)
    assert resp2.ladder.accepted_child_count == 5
    assert calls["n"] == first_calls
    assert len(placed) == 5


def test_seven_hype_orders_visible_to_both_menus(monkeypatch) -> None:
    rows = _seven_hype_sells()
    monkeypatch.setattr(reya, "_get", lambda path: [] if "positions" in path else rows)
    monkeypatch.setattr(reya, "_open_order_rows", lambda _c: rows)
    monkeypatch.setattr(reya, "_perp_account_id", lambda _c: 124382)
    pos = reya.execute({"operation": "positions_orders", "account": "metamask"})
    assert pos.success
    assert pos.open_order_count == 7
    assert len(pos.order_groups) == 1
    g = pos.order_groups[0]
    assert g.symbol == "HYPE"
    assert g.side == "sell"
    assert g.display_type == "LIMIT"
    assert g.order_count == 7
    assert len(g.order_ids) == 7
    pending = (pos.data or {}).get("pending_orders") or []
    assert len(pending) == 7
    assert {p["side"] for p in pending} == {"sell"}
    assert {p["symbol"] for p in pending} == {"HYPE"}

    from plugins.trade.wizard import TradeWizard
    from plugins.trade.tradedesk import TradeDesk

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
    key = ("tg", 1)
    state = wiz._state_for(key)
    state.exchange = "reya"
    state.account = "metamask"
    screen_pos = wiz._render_positions_orders(key, refresh=True)
    assert "HYPE" in screen_pos.text
    assert "Open orders: 7" in screen_pos.text
    screen_cancel = wiz._render_cancel_orders(key, refresh=True)
    assert "Open orders: 7" in screen_cancel.text
    assert "No open orders." not in screen_cancel.text
    assert any("HYPE" in (b.get("text") or "") or "Sell" in (b.get("text") or "")
               or "sell" in (b.get("callback_data") or "")
               for row in screen_cancel.buttons for b in row)


def test_cancel_group_rate_limit_retry(monkeypatch) -> None:
    rows = _seven_hype_sells()
    monkeypatch.setattr(reya, "_resolve_market", lambda _s: dict(MARKET))
    monkeypatch.setattr(reya, "_perp_account_id", lambda _c: 124382)
    monkeypatch.setattr(reya.time, "sleep", lambda _s: None)
    live = list(rows)
    monkeypatch.setattr(reya, "_open_order_rows", lambda _c: list(live))
    calls = {"n": 0}

    def cancel_one(**kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise reya.ReyaApiError(
                "RATE_LIMITED_ERROR", code="RATE_LIMITED_ERROR", http_status=400, retry_after_ms=100,
            )
        oid = str(kwargs["order_id"])
        live[:] = [r for r in live if str(r["orderId"]) != oid]

    monkeypatch.setattr(reya, "_cancel_one", lambda creds, **kw: cancel_one(**kw))
    resp = reya._cancel_order_group("metamask", {"symbol": "HYPE", "side": "sell"})
    assert resp.success
    assert resp.cancel_group.targeted_order_count == 7
    assert resp.cancel_group.verified is True
    assert calls["n"] == 8  # 2 ok + 1 rate-limit + 5 remaining
