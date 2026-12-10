"""Read-only WebTrade2 service layer backed by TradeDesk.

This module deliberately routes only read operations through TradeDesk. Phase 1
has no execution/cancel/position-modification methods.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional

from ..ladder_math import build_ladder_children, ladder_vwap
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..tradedesk import TradeDesk

from ..frontend_binding import direct_frontend_desk
from ..webtrade.preview_plans import PreviewPlanStore

from tradecore.webtrade2_service import (
    WebTrade2ServiceBase,
    _WRITE_CAPS,
    _bool_feature,
    _decimal,
    _first_present,
    _plain,
    _sum_position_pnl,
    _volume_key,
    format_compact_volume,
    format_dynamic_price,
    format_pct_change,
    log,
)


class WebTrade2Service(WebTrade2ServiceBase):
    def __init__(self, desk: Optional[TradeDesk] = None, *, session_secret: str = "webtrade2-preview") -> None:
        self.desk = desk if desk is not None else direct_frontend_desk("perp")
        self.preview_store = PreviewPlanStore(session_secret or "webtrade2-preview", ttl_seconds=300)

    def _execute_read(self, request: Dict[str, Any]) -> Any:
        op = str(request.get("operation") or "")
        if op in _WRITE_CAPS:
            raise ValueError("WRITE_OPERATION_DISABLED")
        return self.desk.execute(request)
