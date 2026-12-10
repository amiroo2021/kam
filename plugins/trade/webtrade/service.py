"""TradeDesk-backed service layer for WebTrade (read + write via TradeDesk)."""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, is_dataclass
from decimal import Decimal, InvalidOperation
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..tradedesk import TradeDesk

from ..frontend_binding import direct_frontend_desk
from ..ladder_math import build_ladder_children, ladder_vwap, quantize_to_increment
from .formatting import format_money, format_pnl, format_price, format_size
from .preview_plans import PreviewPlanStore

from tradecore.webtrade_service import (
    WebTradeServiceBase,
    _BALANCE_CACHE_TTL_SECONDS,
    _POSITIONS_CACHE_TTL_SECONDS,
    _RESOLVE_CACHE_TTL_SECONDS,
    _account_alias,
    _account_label,
    _dec,
    _derive_mark,
    _fmt_dec,
    _to_plain,
    logger,
)


class WebTradeService(WebTradeServiceBase):
    """Thin facade over TradeDesk — no exchange-native secrets escape."""

    registered_previews = False

    @staticmethod
    def _request_from_preview(plan, exchange, account):

        if plan.get("kind") == "order":
            return {
                "operation": "new_order",
                "exchange": exchange,
                "account": account,
                "symbol": plan.get("native_symbol") or plan.get("requested_symbol"),
                "side": plan.get("side"),
                "order_type": "limit",
                "volume": plan.get("final_size"),
                "price": plan.get("final_price"),
            }
        exec_body = plan.get("exec") or {}
        return {
            "operation": "ladder",
            "exchange": exchange,
            "account": account,
            "symbol": exec_body.get("symbol") or plan.get("native_symbol"),
            "side": exec_body.get("side") or plan.get("side"),
            "distribution": exec_body.get("distribution") or plan.get("distribution"),
            "order_count": exec_body.get("order_count") or plan.get("order_count"),
            "total_volume": exec_body.get("total_volume") or plan.get("requested_total_size"),
            "start_price": exec_body.get("start_price") or plan.get("start_price"),
            "end_price": exec_body.get("end_price") or plan.get("end_price"),
            # Audit only — agents may ignore; execution still uses same inputs.
            "preview_children": plan.get("children"),
        }

    def __init__(
        self,
        desk: Optional[TradeDesk] = None,
        cache_ttl: float = _POSITIONS_CACHE_TTL_SECONDS,
        preview_store: Optional[PreviewPlanStore] = None,
        session_secret: str = "webtrade-dev-secret",
    ) -> None:
        self.desk = desk if desk is not None else direct_frontend_desk("perp")
        self.cache_ttl = float(cache_ttl)
        self.resolve_cache_ttl = _RESOLVE_CACHE_TTL_SECONDS
        self.balance_cache_ttl = _BALANCE_CACHE_TTL_SECONDS
        self._lock = Lock()
        # key -> (expires_at, timing_ms, CanonicalResponse-like dict payload)
        self._po_cache: Dict[Tuple[str, str], Tuple[float, float, Dict[str, Any]]] = {}
        # (exchange, account) -> (expires_at, timing_ms, normalized financials)
        self._bal_cache: Dict[Tuple[str, str], Tuple[float, float, Dict[str, Any]]] = {}
        # (exchange, account, symbol_key) -> (expires_at, payload)
        self._resolve_cache: Dict[Tuple[str, str, str], Tuple[float, Dict[str, Any]]] = {}
        self.previews = preview_store or PreviewPlanStore(session_secret, ttl_seconds=300)

    def set_tp(self, exchange: str, account: str, symbol: str, price: str) -> Dict[str, Any]:
        return self._execute_write(
            "set_tp",
            exchange,
            account,
            {"symbol": str(symbol or "").strip(), "price": str(price or "").strip()},
        )

    def set_sl(self, exchange: str, account: str, symbol: str, price: str) -> Dict[str, Any]:
        return self._execute_write(
            "set_sl",
            exchange,
            account,
            {"symbol": str(symbol or "").strip(), "price": str(price or "").strip()},
        )

    def close_position(self, exchange: str, account: str, symbol: str) -> Dict[str, Any]:
        return self._execute_write(
            "close_position",
            exchange,
            account,
            {"symbol": str(symbol or "").strip()},
        )

    # --- New order / ladder preview + execute ---------------------------------

    def _round_order_price(self, exchange: str, price: Decimal, resolved: Dict[str, Any]) -> Decimal:
        px_inc, _ = self._meta_increments(resolved)
        if str(exchange).lower() == "hyperliquid":
            try:
                from ..agents.x_hyperliquid_agent import _normalize_hyperliquid_order_price

                # szDecimals is size precision; HL price normalizer still needs it.
                inst = resolved.get("instrument") or {}
                sz_decimals = inst.get("size_decimals") or inst.get("sz_decimals")
                return _normalize_hyperliquid_order_price(price, sz_decimals)
            except Exception:
                pass
        return quantize_to_increment(price, px_inc)

    def _venue_children(self, exchange, params):
        from ..agents.x_hyperliquid_agent import _build_ladder_order_requests, _decimal_from_request
        orders, submitted = _build_ladder_order_requests(**params)
        children = [{"price": format((_decimal_from_request(o.get("limit_px")) or Decimal("0")).normalize(), "f"),
                     "size": format((_decimal_from_request(o.get("sz")) or Decimal("0")).normalize(), "f")}
                    for o in orders]
        return children, submitted, ladder_vwap(children)

    def _pick(self, exchange, account, requested):
        from plugins.trade.instrument_picker import (
            INSTRUMENT_PICK_MAX,
            resolve_with_candidates,
        )

        return resolve_with_candidates(
            self.desk,
            exchange,
            account,
            requested,
            limit=INSTRUMENT_PICK_MAX,
        )
