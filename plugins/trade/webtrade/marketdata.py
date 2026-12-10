"""Server-side OHLCV fetchers for WebTrade charts.

Candles always come from the selected exchange's public market data where
available. Unsupported venues return an explicit error — never fake data.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tradecore import public_candles as _reader
from tradecore.public_candles import (
    _arcus_market_symbol, _binance_symbol, _normalize_candle, _orderly_symbol_from_any,
)
from tradecore.web_candles import SUPPORTED_TFS, fetch_candles as _read_candles

(_BINANCE_INTERVAL, _HL_INTERVAL, _PHEMEX_RESOLUTION, _MEXC_INTERVAL,
 _ORDERLY_INTERVAL, _ARCUS_INTERVAL) = _reader.interval_tables()
_ARCUS_API_BASE = "https://api.arcus.xyz"


def _http_json(url: str, *, method: str = "GET", body: Optional[dict] = None, timeout: int = 20) -> Any:
    data = None
    headers = {"User-Agent": "Hermes-WebTrade/1.0", "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 public market data
        return json.loads(resp.read().decode("utf-8"))


def fetch_binance_candles(symbol: str, tf: str, *, market: str = "spot", limit: int = 300) -> List[Dict[str, Any]]:
    return _reader.fetch_binance_candles(
        symbol, tf, market=market, limit=limit,
        intervals=_BINANCE_INTERVAL, read=_http_json, normalize=_normalize_candle, native_symbol=_binance_symbol,
    )


def fetch_hyperliquid_candles(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    return _reader.fetch_hyperliquid_candles(
        symbol, tf, limit,
        intervals=_HL_INTERVAL, read=_http_json, normalize=_normalize_candle, now=time.time,
    )


def fetch_phemex_candles(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    return _reader.fetch_phemex_candles(
        symbol, tf, limit,
        intervals=_PHEMEX_RESOLUTION, read=_http_json, normalize=_normalize_candle, now=time.time,
    )


def fetch_mexc_candles(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    return _reader.fetch_mexc_candles(
        symbol, tf, limit,
        intervals=_MEXC_INTERVAL, read=_http_json, normalize=_normalize_candle,
    )


def fetch_raydium_candles(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    return _reader.fetch_raydium_candles(
        symbol, tf, limit,
        intervals=_ORDERLY_INTERVAL, read=_http_json, normalize=_normalize_candle, native_symbol=_orderly_symbol_from_any,
    )


def fetch_arcus_candles(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    return _reader.fetch_arcus_candles(
        symbol, tf, limit,
        intervals=_ARCUS_INTERVAL, read=_http_json, normalize=_normalize_candle, native_symbol=_arcus_market_symbol, now=time.time, api_base=_ARCUS_API_BASE,
    )


def fetch_candles(exchange: str, account: str, symbol: str, tf: str, limit: int = 300, *, desk=None) -> Dict[str, Any]:
    def default_desk():
        from ..frontend_binding import direct_frontend_desk
        return direct_frontend_desk("perp")
    return _read_candles(exchange, account, symbol, tf, limit, desk=desk, desk_factory=default_desk)
