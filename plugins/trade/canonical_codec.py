"""Round-trip canonical results without dropping typed fields."""
from __future__ import annotations

from dataclasses import fields, is_dataclass
from decimal import Decimal
from typing import Any, Optional

from plugins.trade.canonical import (
    CanonicalBalance,
    CanonicalCancelGroupResult,
    CanonicalError,
    CanonicalInstrument,
    CanonicalLadderResult,
    CanonicalMarketPrice,
    CanonicalOrderGroup,
    CanonicalOrderResult,
    CanonicalPortfolioSummary,
    CanonicalPosition,
    CanonicalPositionActionResult,
    CanonicalResponse,
    CanonicalTickersBatch,
)


def _build(cls, data: Optional[dict]):
    if data is None:
        return None
    kwargs = {}
    for field in fields(cls):
        if field.name in data:
            kwargs[field.name] = data[field.name]
    return cls(**kwargs)


def response_from_dict(data: dict) -> CanonicalResponse:
    positions = data.get("positions")
    groups = data.get("order_groups")
    tickers = (data.get("tickers_batch") or {}).get("tickers") if data.get("tickers_batch") else None
    batch = None
    if data.get("tickers_batch") is not None:
        raw = dict(data["tickers_batch"])
        raw["tickers"] = {key: _build(CanonicalMarketPrice, value) for key, value in (tickers or {}).items()}
        raw["failed_symbols"] = tuple(raw.get("failed_symbols") or ())
        raw["stale_symbols"] = tuple(raw.get("stale_symbols") or ())
        batch = _build(CanonicalTickersBatch, raw)
    error = data.get("error")
    return CanonicalResponse(
        success=bool(data.get("success")),
        operation=str(data.get("operation") or ""),
        exchange=str(data.get("exchange") or ""),
        account=str(data.get("account") or ""),
        balance=_build(CanonicalBalance, data.get("balance")),
        portfolio_summary=_build(CanonicalPortfolioSummary, data.get("portfolio_summary")),
        positions=None if positions is None else [_build(CanonicalPosition, row) for row in positions],
        open_order_count=data.get("open_order_count"),
        order_groups=None if groups is None else [_build(CanonicalOrderGroup, row) for row in groups],
        instrument=_build(CanonicalInstrument, data.get("instrument")),
        market_price=_build(CanonicalMarketPrice, data.get("market_price")),
        tickers_batch=batch,
        order=_build(CanonicalOrderResult, data.get("order")),
        ladder=_build(CanonicalLadderResult, data.get("ladder")),
        cancel_group=_build(CanonicalCancelGroupResult, data.get("cancel_group")),
        position_action=_build(CanonicalPositionActionResult, data.get("position_action")),
        order_state=data.get("order_state"),
        data=data.get("data"),
        error=_build(CanonicalError, error) if error else None,
    )


def protection_plan_to_dict(plan: Any) -> dict:
    payload = {}
    for field in fields(plan):
        value = getattr(plan, field.name)
        payload[field.name] = _encode(value)
    return payload


def protection_plan_from_dict(data: dict, plan_cls, target_cls, exclusion_cls):
    kwargs = {}
    for field in fields(plan_cls):
        if field.name not in data:
            continue
        raw = data[field.name]
        if field.name == "targets":
            kwargs[field.name] = [_build(target_cls, _decode_decimals(row)) for row in raw]
        elif field.name == "exclusions":
            kwargs[field.name] = [_build(exclusion_cls, row) for row in raw]
        else:
            kwargs[field.name] = _decode_value(raw)
    return plan_cls(**kwargs)


def _encode(value: Any) -> Any:
    if isinstance(value, Decimal):
        return {"__decimal__": str(value)}
    if is_dataclass(value):
        return {item.name: _encode(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if isinstance(value, dict):
        return {key: _encode(item) for key, item in value.items()}
    return value


def _decode_value(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"__decimal__"}:
        return Decimal(value["__decimal__"])
    if isinstance(value, list):
        return [_decode_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _decode_value(item) for key, item in value.items()}
    return value


def _decode_decimals(row: dict) -> dict:
    return {key: _decode_value(value) for key, value in row.items()}
