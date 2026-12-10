"""Exchange OHLCV fetchers for TradeDesk ``candles`` operations.

WebTrade must not grow per-exchange if/elif chains. Agents either call these
helpers (when their candle path is plain REST) or return explicit UNSUPPORTED /
UNAVAILABLE errors with a documented reason.

Contract:
- input: canonical native symbol from the exchange resolver
- output: normalized OHLCV list
- no exchange-specific symbol rewriting in WebTrade UI code
- no Binance fallback unless a venue explicitly uses it as its official source
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
import gzip
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from tradecore import candle_payloads as _payloads
from tradecore import candle_read as _read
from tradecore.candle_read import (
    _apex_interval, _hibachi_market_symbol, _normalize_candle_time_units,
    _qfex_resolution, _rise_symbol, candle_error_class,
)

from .canonical import make_failure, make_success


_WALLET_HEX_PATTERN = re.compile(r"^0x[a-fA-F0-9]{40}$")


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def _load_dotenv_values(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}
    values: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        try:
            text = path.read_text(encoding="latin-1")
        except OSError:
            return {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1].replace('\\"', '"').replace('\\\\', '\\')
        values[key] = value
    return values


def _http_json(url: str, timeout: int = 20) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Hermes-KAM/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 public market data
        data = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(data)
    except Exception:
        return data


from tradecore.marketdata import (
    SUPPORTED_TFS, _TF_SECONDS, _extract_ts_ms, _resample_1m, _scaled_float,
    finalize_candles, normalize_candle,
)


# ---------------------------------------------------------------------------
# Apex
# ---------------------------------------------------------------------------

def _apex_symbol_meta(symbol: str, *, base: str = "https://omni.apex.exchange") -> Dict[str, Any] | None:
    from tradecore.venues import apex_candles
    return apex_candles.symbol_meta(symbol, read=_http_json, base=base)


def fetch_apex(symbol: str, tf: str, limit: int = 300, *, base: str = "https://omni.apex.exchange") -> List[Dict[str, Any]]:
    from tradecore.venues import apex_candles
    return apex_candles.fetch_apex(symbol, tf, limit, base=base, read=_http_json,
                                   lookup=_apex_symbol_meta, now=time.time)


# ---------------------------------------------------------------------------
# QFEX
# ---------------------------------------------------------------------------

def _qfex_resample(rows: Sequence[Dict[str, Any]], tf: str, limit: int) -> List[Dict[str, Any]]:
    return _resample_1m(rows, _TF_SECONDS[tf], limit)


def fetch_qfex(symbol: str, tf: str, limit: int = 300, *, base: str = "https://api.qfex.com") -> List[Dict[str, Any]]:
    sym = str(symbol or "").strip().upper()
    if tf not in _TF_SECONDS:
        raise ValueError("UNSUPPORTED_TIMEFRAME")
    res = _qfex_resolution(tf)
    secs = _TF_SECONDS[tf]
    rows_req = max(limit * max(secs // 60, 1) * 2, limit * 2, 120)
    end = datetime.now(timezone.utc)
    start = end - timedelta(seconds=rows_req * 60)
    params = {
        "resolution": res,
        "fromISO": start.isoformat().replace("+00:00", "Z"),
        "toISO": end.isoformat().replace("+00:00", "Z"),
    }
    url = f"{base.rstrip('/')}/candles/{urllib.parse.quote(sym)}?{urllib.parse.urlencode(params)}"
    data = _http_json(url, timeout=20)
    out = _payloads.qfex_rows(data, normalize=normalize_candle)
    if not out:
        raise RuntimeError(f"CANDLES_UNAVAILABLE: QFEX returned no candles for {symbol}")
    out = finalize_candles(out, limit) if tf == "1m" else _qfex_resample(out, tf, limit)
    return out


# ---------------------------------------------------------------------------
# Rise
# ---------------------------------------------------------------------------

_RISE_MARKET_CACHE: Dict[str, Any] = {"ts": 0.0, "by_sym": {}}
_RISE_QUOTE_SUFFIXES = {"USD", "USDT", "USDC", "PERP"}
_RISE_TRADE_CACHE: Dict[str, Any] = {"market_id": "", "ts": 0.0, "rows": []}
_RISE_TRADE_CACHE_TTL_SECONDS = 30


def _rise_alias_keys(symbol: str) -> List[str]:
    raw = _rise_symbol(symbol)
    keys: List[str] = []
    if raw and raw != "UNKNOWN":
        keys.append(raw)
    if "-" in raw:
        base, rest = raw.split("-", 1)
        if rest in _RISE_QUOTE_SUFFIXES and base:
            keys.append(base)
    compact = raw.replace("-", "").replace("/", "").replace("_", "")
    if compact and compact not in keys:
        keys.append(compact)
    for suffix in ("USDT", "USDC", "USD", "PERP"):
        if compact.endswith(suffix) and len(compact) > len(suffix):
            base = compact[: -len(suffix)]
            if base and base not in keys:
                keys.append(base)
            break
    return keys


def _rise_market_id(symbol: str, *, api_base: str) -> Optional[str]:
    text = str(symbol or "").strip().upper()
    if not text:
        return None
    if text.isdigit():
        return text
    now = time.time()
    if now - float(_RISE_MARKET_CACHE.get("ts") or 0) > 300 or not _RISE_MARKET_CACHE.get("by_sym"):
        data = _http_json(f"{api_base.rstrip('/')}/v1/markets", timeout=20)
        markets: List[Dict[str, Any]] = []
        if isinstance(data, dict):
            inner = data.get("data")
            if isinstance(inner, dict):
                markets = inner.get("markets") or []
            elif isinstance(inner, list):
                markets = inner
            else:
                markets = data.get("markets") or []
        by_sym: Dict[str, str] = {}
        for m in markets:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("market_id") or "").strip()
            if not mid:
                continue
            cfg = m.get("config") if isinstance(m.get("config"), dict) else {}
            names = [cfg.get("name"), m.get("display_name"), m.get("base_asset_symbol"), m.get("underlying")]
            for n in names:
                for key in _rise_alias_keys(str(n or "")):
                    if key and key not in by_sym:
                        by_sym[key] = mid
        _RISE_MARKET_CACHE["ts"] = now
        _RISE_MARKET_CACHE["by_sym"] = by_sym
    by_sym = _RISE_MARKET_CACHE.get("by_sym") or {}
    for key in _rise_alias_keys(text):
        if key in by_sym:
            return by_sym[key]
    compact = text.replace("/", "").replace("-", "").replace("_", "")
    if compact in by_sym:
        return by_sym[compact]
    for suffix in ("USDC", "USDT", "USD"):
        if compact.endswith(suffix) and compact[: -len(suffix)] in by_sym:
            return by_sym[compact[: -len(suffix)]]
    base = text.split("/")[0].split("-")[0]
    return by_sym.get(base)


def _rise_trade_history_page(market_id: str, *, api_base: str, page: int = 1, limit: int = 1000) -> List[Dict[str, Any]]:
    params = {"market_id": str(market_id), "page": str(page), "limit": str(min(max(int(limit), 1), 1000))}
    url = f"{api_base.rstrip('/')}/v1/markets/id/{market_id}/trade-history?{urllib.parse.urlencode(params)}"
    payload = _http_json(url, timeout=30)
    return _payloads.rise_trades(payload, extract_ms=_extract_ts_ms)


def _rise_trade_history_1m_candles(symbol: str, market_id: str, api_base: str, *, min_history_minutes: int = 0) -> List[Dict[str, Any]]:
    now = time.time()
    cache = _RISE_TRADE_CACHE
    cached_market = str(cache.get("market_id") or "")
    cached_rows = cache.get("rows")
    cached_ts = float(cache.get("ts") or 0)
    if cached_market == market_id and now - cached_ts <= _RISE_TRADE_CACHE_TTL_SECONDS:
        if isinstance(cached_rows, list) and cached_rows:
            if not min_history_minutes:
                return cached_rows
            span_ms = int(min_history_minutes) * 60_000
            latest_ts = int(cached_rows[-1]["time"])
            oldest_ts = int(cached_rows[0]["time"])
            if latest_ts - oldest_ts >= span_ms:
                return cached_rows

    limit = 1000
    seen_ids: set[str] = set()
    rows_by_id: Dict[str, Dict[str, Any]] = {}
    page = 1
    latest_ts: Optional[int] = None
    oldest_ts: Optional[int] = None
    target_start_ms: Optional[int] = None
    max_pages = 100
    while page <= max_pages:
        page_rows = _rise_trade_history_page(market_id, api_base=api_base, page=page, limit=limit)
        if not page_rows:
            break
        if latest_ts is None:
            latest_ts = int(page_rows[0]["time"])
            if min_history_minutes:
                target_start_ms = latest_ts - int(min_history_minutes) * 60_000
        new_rows = 0
        for trade in page_rows:
            trade_id = str(trade.get("id") or "")
            if trade_id and trade_id in seen_ids:
                continue
            if trade_id:
                seen_ids.add(trade_id)
                rows_by_id[trade_id] = trade
            else:
                key = f"{trade['time']}:{trade['open']}:{trade['volume']}:{len(rows_by_id)}"
                rows_by_id[key] = trade
            new_rows += 1
            ts = int(trade["time"])
            oldest_ts = ts if oldest_ts is None else min(oldest_ts, ts)
        if new_rows == 0:
            break
        if target_start_ms is not None and oldest_ts is not None and oldest_ts <= target_start_ms:
            break
        page += 1

    if not rows_by_id:
        raise RuntimeError(f"CANDLES_UNAVAILABLE: Rise trade-history returned no usable trades for market {market_id}")
    candles = _read.minute_trade_bars(rows_by_id.values())
    if not candles:
        raise RuntimeError(f"CANDLES_UNAVAILABLE: Rise trade-history produced no 1m candles for {symbol}")
    _RISE_TRADE_CACHE.update({"market_id": market_id, "ts": now, "rows": candles})
    return candles


def _rise_fetch_trade_candles(symbol: str, market_id: str, target_sec: int, limit: int, *, api_base: str) -> List[Dict[str, Any]]:
    required_1m = max(limit, 1)
    if target_sec > 60:
        required_1m = max(required_1m, int((target_sec // 60) * limit))
        if target_sec % 60:
            required_1m = max(required_1m, int(((target_sec // 60) + 1) * limit))
    base_1m = _rise_trade_history_1m_candles(symbol, market_id, api_base, min_history_minutes=required_1m)
    if target_sec <= 60:
        return finalize_candles(base_1m, limit)
    return _resample_1m(base_1m, target_sec, limit)


def fetch_rise(symbol: str, tf: str, limit: int = 300, *, api_base: str = "https://api.rise.trade") -> List[Dict[str, Any]]:
    sec = _TF_SECONDS.get(tf)
    if not sec:
        raise ValueError("UNSUPPORTED_TIMEFRAME")
    market_id = _rise_market_id(symbol, api_base=api_base)
    if market_id is None:
        raise RuntimeError(f"CANDLES_UNAVAILABLE: Rise market not found for {symbol!r}")
    # Rise does not expose a native OHLC endpoint; build candles from
    # historical market trades (1m base candles only) and resample locally.
    return _rise_fetch_trade_candles(symbol, market_id, sec, limit, api_base=api_base)


# ---------------------------------------------------------------------------
# Perpl
# ---------------------------------------------------------------------------

def fetch_perpl(symbol: str, tf: str, limit: int = 300, *, account: str = "") -> List[Dict[str, Any]]:
    sec = _TF_SECONDS.get(tf)
    if not sec:
        raise ValueError("UNSUPPORTED_TIMEFRAME")
    if not account:
        raise RuntimeError("CANDLES_UNAVAILABLE: Perpl account is required for candle access")
    from .agents import x_perpl_agent as perpl  # local import to avoid cycle

    creds = perpl._credentials(account)
    if not creds:
        raise RuntimeError(f"CANDLES_UNAVAILABLE: Unknown Perpl account {account!r}")
    markets = perpl._markets_index(str(creds["api_url"]))
    matched = perpl._match_market(symbol, markets)
    if matched is None:
        raise RuntimeError(f"CANDLES_UNAVAILABLE: Perpl market not found for {symbol!r}")
    mid = int(matched["id"])
    price_decimals = int(matched.get("price_decimals") or 0)
    price_scale = float(10 ** max(price_decimals, 0)) if price_decimals >= 0 else 1.0

    # Keep each authenticated request within a smaller window; Perpl rejects
    # oversized range requests with HTTP 400 on some markets.
    target_1m = max(limit * max(sec // 60, 1) + 50, 100)
    max_chunk_1m = 250
    max_pages = 8
    candles_by_time: Dict[int, Dict[str, Any]] = {}
    remaining = target_1m
    to_ms = int(time.time() * 1000)
    for _page in range(max_pages):
        chunk_1m = min(max_chunk_1m, remaining)
        from_ms = to_ms - chunk_1m * 60_000
        path = f"/v1/market-data/{mid}/candles/60/{from_ms}-{to_ms}"
        status, data, body = perpl._signed_request(creds, "GET", path, timeout=30.0)
        if status != 200 or not isinstance(data, dict):
            detail = ""
            if isinstance(data, dict):
                detail = str(data.get('message') or data.get('error') or data)
            elif isinstance(body, str):
                detail = body[:200]
            raise RuntimeError(f"CANDLES_UNAVAILABLE: Perpl candles request failed HTTP {status}{': ' + detail if detail else ''}")
        rows = data.get("d") or []
        if not isinstance(rows, list) or not rows:
            if candles_by_time:
                break
            raise RuntimeError(f"CANDLES_UNAVAILABLE: Empty Perpl candles for {symbol}")
        candles = _payloads.perpl_rows(rows, price_scale=price_scale, normalize=normalize_candle, scale=_scaled_float)
        for candle in candles:
            candles_by_time[candle["time"]] = candle
        oldest = min(candles_by_time) if candles_by_time else None
        if oldest is None or oldest <= from_ms:
            break
        remaining = max(0, remaining - chunk_1m)
        to_ms = from_ms
        if remaining <= 0:
            break
    out = sorted(candles_by_time.values(), key=lambda c: c["time"])
    if not out:
        raise RuntimeError(f"CANDLES_UNAVAILABLE: Perpl returned no usable candles for {symbol}")
    base = finalize_candles(out, max(limit * max(sec // 60, 1) * 2, limit * 2, 120))
    return finalize_candles(base, limit) if sec <= 60 else _resample_1m(base, sec, limit)


# ---------------------------------------------------------------------------
# Previously verified adapters (delegates to WebTrade marketdata helpers)
# ---------------------------------------------------------------------------

def fetch_phemex(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    from plugins.trade.webtrade import marketdata as md
    return md.fetch_phemex_candles(symbol, tf, limit=limit)


def fetch_mexc(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    from plugins.trade.webtrade import marketdata as md
    return md.fetch_mexc_candles(symbol, tf, limit=limit)


def fetch_raydium(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    from plugins.trade.webtrade import marketdata as md
    return md.fetch_raydium_candles(symbol, tf, limit=limit)


def fetch_arcus(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    from plugins.trade.webtrade import marketdata as md
    return md.fetch_arcus_candles(symbol, tf, limit=limit)


def fetch_pacifica(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    interval = _TF_SECONDS.get(tf)
    if not interval:
        raise ValueError("UNSUPPORTED_TIMEFRAME")
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise RuntimeError("CANDLES_UNAVAILABLE: Empty Pacifica symbol")
    limit_n = max(1, min(int(limit), 1000))
    start_time = int((time.time() * 1000) - (interval * max(limit_n, 1) * 2 * 1000))
    url = "https://api.pacifica.fi/api/v1/kline"
    qs = urllib.parse.urlencode({"symbol": sym, "interval": tf, "start_time": start_time})
    data = _http_json(f"{url}?{qs}", timeout=20)
    out = _payloads.pacifica_rows(data, sym=sym, normalize=normalize_candle)
    out = finalize_candles(out, max(limit_n * 2, 120))
    if interval > 60:
        out = _resample_1m(out, interval, limit_n)
    return finalize_candles(out, limit_n)


def _nado_gateway_query(payload: Dict[str, Any], *, base: str = "https://api.prod.nado.xyz/gateway/v1") -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{base.rstrip('/')}/query",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate, br",
            "User-Agent": "Hermes-KAM/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 public docs API
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
    if b"\x1f\x8b" in raw[:4] or "gzip" in enc:
        raw = gzip.decompress(raw)
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError("Nado gateway returned a non-object JSON payload.")
    return parsed


def _nado_archive_query(payload: Dict[str, Any], *, base: str = "https://api.prod.nado.xyz/archive/v1") -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        base.rstrip('/'),
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate, br",
            "User-Agent": "Hermes-KAM/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 public docs API
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
    if b"\x1f\x8b" in raw[:4] or "gzip" in enc:
        raw = gzip.decompress(raw)
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError("Nado archive returned a non-object JSON payload.")
    return parsed


def _nado_resolve_product_id(symbol: str) -> tuple[int, str]:
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise RuntimeError("CANDLES_UNAVAILABLE: Empty Nado symbol")
    payload = _nado_gateway_query({"type": "symbols"})
    if str(payload.get("status") or "").lower() != "success":
        raise RuntimeError(str(payload.get("error") or "symbols query failed"))
    symbols = (payload.get("data") or {}).get("symbols") or {}
    if not isinstance(symbols, dict):
        raise RuntimeError("Nado symbols payload missing symbols map")
    candidates = [sym, f"{sym}-PERP", sym.removesuffix("-PERP")]
    for row in symbols.values():
        if not isinstance(row, dict):
            continue
        key = str(row.get("symbol") or "").upper()
        if key in candidates or str(row.get("display_name") or "").upper() in candidates:
            try:
                return int(row["product_id"]), key
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"CANDLES_UNAVAILABLE: Invalid Nado product for {sym}") from exc
    raise RuntimeError(f"CANDLES_UNAVAILABLE: Nado product not found for {sym}")


def fetch_nado(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    granularity = _TF_SECONDS.get(tf)
    if not granularity:
        raise ValueError("UNSUPPORTED_TIMEFRAME")
    pid, _nado_symbol = _nado_resolve_product_id(symbol)
    limit_n = max(1, min(int(limit), 500))
    payload = {"candlesticks": {"product_id": pid, "granularity": int(granularity), "limit": limit_n}}
    data = _nado_archive_query(payload)
    out = _payloads.nado_rows(data, symbol=symbol, normalize=normalize_candle, scale=_scaled_float)
    out = finalize_candles(out, limit_n)
    if granularity > 60 and granularity != _TF_SECONDS.get(tf):
        out = _resample_1m(out, granularity, limit_n)
    return finalize_candles(out, limit_n)


def fetch_hyperliquid(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    from plugins.trade.webtrade import marketdata as md
    return md.fetch_hyperliquid_candles(symbol, tf, limit=limit)


def fetch_binance(symbol: str, tf: str, limit: int = 300, *, market: str = "spot") -> List[Dict[str, Any]]:
    from plugins.trade.webtrade import marketdata as md
    return md.fetch_binance_candles(symbol, tf, limit=limit, market=market)


def fetch_ondoperps(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    from plugins.trade.webtrade import marketdata as md
    return md.fetch_ondoperps_candles(symbol, tf, limit=limit)


_EDGEX_KLINE_TYPE = {
    "1m": "MINUTE_1",
    "5m": "MINUTE_5",
    "15m": "MINUTE_15",
    "30m": "MINUTE_30",
    "1h": "HOUR_1",
    "4h": "HOUR_4",
    "1D": "DAY_1",
}


def _edgex_metadata() -> Dict[str, Any]:
    payload = _http_json("https://edgex-prod-v2.edgex.exchange/api/v2/public/meta/getMetaData", timeout=30)
    if not isinstance(payload, dict) or str(payload.get("code") or "").upper() not in {"SUCCESS", "0"}:
        raise RuntimeError("METADATA_UNAVAILABLE")
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        raise RuntimeError("METADATA_UNAVAILABLE")
    return data


def _edgex_resolve_contract(symbol: str) -> Optional[tuple[str, str]]:
    text = str(symbol or "").strip().upper()
    if not text:
        return None
    try:
        rows = _edgex_metadata().get("contractList") or []
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    normalized = text.replace("/", "").replace("-", "").replace("_", "")
    for row in rows:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("contractId") or "").strip()
        cname = str(row.get("contractName") or "").strip().upper()
        if not cid or not cname:
            continue
        cname_norm = cname.replace("/", "").replace("-", "").replace("_", "")
        if normalized == cname_norm or normalized == cname_norm.replace("USDT", "USDC") or normalized == cname_norm.replace("USDC", "USDT") or normalized == cname_norm.replace("USD", "USDT"):
            return cid, cname
        if normalized == cname_norm[:-4] if cname_norm.endswith(("USDT", "USDC")) else False:
            return cid, cname
    return None


def fetch_edgex(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    kline_type = _EDGEX_KLINE_TYPE.get(tf)
    if not kline_type:
        raise ValueError("UNSUPPORTED_TIMEFRAME")
    resolved = _edgex_resolve_contract(symbol)
    if not resolved:
        raise RuntimeError(f"CANDLES_UNAVAILABLE: EdgeX contract not found for {symbol}")
    contract_id, native = resolved
    count = max(1, min(int(limit), 1000))
    end_ms = int(time.time() * 1000)
    start_ms = max(0, end_ms - count * _TF_SECONDS[tf] * 1000 * 3)
    params = {
        "contractId": contract_id,
        "klineType": kline_type,
        "filterBeginKlineTimeInclusive": str(start_ms),
        "filterEndKlineTimeExclusive": str(end_ms),
        "priceType": "LAST_PRICE",
        "size": str(count),
    }
    payload = _http_json(f"https://edgex-prod-v2.edgex.exchange/api/v2/public/quote/getKline?{urllib.parse.urlencode(params)}", timeout=30)
    candles = _payloads.edgex_rows(payload, symbol=symbol, normalize=normalize_candle)
    return finalize_candles(candles, count)


_LIGHTER_MARKET_CACHE: Dict[str, Any] = {"ts": 0.0, "by_sym": {}, "by_id": {}}


def _lighter_api_base() -> str:
    return "https://mainnet.zklighter.elliot.ai"


def _lighter_markets() -> Dict[str, Any]:
    now = time.time()
    cache = _LIGHTER_MARKET_CACHE
    if now - float(cache.get("ts") or 0.0) < 300 and cache.get("by_sym"):
        return cache
    payload = _http_json(f"{_lighter_api_base()}/api/v1/orderBooks")
    by_sym: Dict[str, Any] = {}
    by_id: Dict[str, Any] = {}
    markets = []
    if isinstance(payload, dict):
        for key in ("c", "data", "markets", "orderBooks", "order_books"):
            value = payload.get(key)
            if isinstance(value, list):
                markets = value
                break
    elif isinstance(payload, list):
        markets = payload
    for m in markets:
        if not isinstance(m, dict):
            continue
        mid = m.get("market_id") or m.get("id") or m.get("marketId")
        sym = m.get("symbol") or m.get("ticker") or m.get("market_symbol") or m.get("name")
        if mid is None or not sym:
            continue
        by_sym[str(sym).strip().upper()] = m
        by_id[str(mid).strip()] = m
    cache.update({"ts": now, "by_sym": by_sym, "by_id": by_id})
    return cache


def _lighter_market_id(symbol: str) -> str:
    text = str(symbol or "").strip().upper()
    if not text:
        raise RuntimeError("CANDLES_UNAVAILABLE: Empty Lighter symbol")
    cache = _lighter_markets()
    by_sym = cache.get("by_sym") or {}
    if text in by_sym:
        m = by_sym[text]
        mid = m.get("market_id") or m.get("id") or m.get("marketId")
        if mid is not None:
            return str(mid)
    if text in cache.get("by_id") or {}:
        return text
    # Be permissive with BTC/BTC-PERP style display labels.
    for key, m in by_sym.items():
        key_norm = key.replace("-PERP", "").replace("/", "").replace("_", "")
        text_norm = text.replace("-PERP", "").replace("/", "").replace("_", "")
        if key_norm == text_norm:
            mid = m.get("market_id") or m.get("id") or m.get("marketId")
            if mid is not None:
                return str(mid)
    raise RuntimeError(f"CANDLES_UNAVAILABLE: Unknown Lighter market for {symbol}")


def _lighter_candles_json(market_id: str, resolution: str, start_ts_ms: int, end_ts_ms: int, count_back: int) -> Dict[str, Any]:
    params = {
        "market_id": str(market_id),
        "resolution": resolution,
        "start_timestamp": str(int(start_ts_ms)),
        "end_timestamp": str(int(end_ts_ms)),
        "count_back": str(int(count_back)),
        "set_timestamp_to_end": "false",
    }
    url = f"{_lighter_api_base()}/api/v1/candles?{urllib.parse.urlencode(params)}"
    payload = _http_json(url, timeout=30)
    if not isinstance(payload, dict):
        raise RuntimeError(f"CANDLES_UNAVAILABLE: Lighter candles returned unexpected payload for market {market_id}")
    return payload


def fetch_lighter(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    if tf not in _TF_SECONDS:
        raise ValueError("UNSUPPORTED_TIMEFRAME")
    sec = _TF_SECONDS[tf]
    market_id = _lighter_market_id(symbol)
    count_back = max(1, min(int(limit), 500))
    end_ts_ms = int(time.time() * 1000)
    start_ts_ms = max(0, end_ts_ms - (count_back * sec * 1000 * 2))
    payload = _lighter_candles_json(market_id, tf, start_ts_ms, end_ts_ms, count_back)
    candles = _payloads.lighter_rows(payload, symbol=symbol, normalize=normalize_candle)
    return _resample_1m(candles, sec, limit)


_HIBACHI_INTERVAL = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "4h": "4h",
    "1D": "1d",
}


def fetch_hibachi(symbol: str, tf: str, limit: int = 300) -> List[Dict[str, Any]]:
    interval = _HIBACHI_INTERVAL.get(tf)
    if not interval:
        raise ValueError("UNSUPPORTED_TIMEFRAME")
    market_symbol = _hibachi_market_symbol(symbol)
    count = max(1, min(int(limit), 500))
    end_ms = int(time.time() * 1000)
    start_ms = max(0, end_ms - count * _TF_SECONDS[tf] * 1000 * 3)
    params = {
        "symbol": market_symbol,
        "interval": interval,
        "fromMs": str(start_ms),
        "toMs": str(end_ms),
    }
    payload = _http_json(f"https://data-api.hibachi.xyz/market/data/klines?{urllib.parse.urlencode(params)}", timeout=30)
    candles = _payloads.hibachi_rows(payload, symbol=symbol, normalize=normalize_candle)
    return finalize_candles(candles, count)


FETCHERS: Dict[str, Callable[..., List[Dict[str, Any]]]] = {
    "binance": fetch_binance,
    "hyperliquid": fetch_hyperliquid,
    "phemex": fetch_phemex,
    "mexc": fetch_mexc,
    "raydium": fetch_raydium,
    "arcus": fetch_arcus,
    "rise": fetch_rise,
    "perpl": fetch_perpl,
    "pacifica": fetch_pacifica,
    "nado": fetch_nado,
    "apex": fetch_apex,
    "hibachi": fetch_hibachi,
    "qfex": fetch_qfex,
    "ondoperps": fetch_ondoperps,
    "edgex": fetch_edgex,
    "lighter": fetch_lighter,
}

UNSUPPORTED_NATIVE_CANDLES: Dict[str, str] = {
    "perpl": (
        "Public REST hosts api.perpl.xyz (DNS NXDOMAIN), app.perpl.xyz (SPA HTML), perpl.xyz (marketing page). "
        "Authenticated SDK path exposes /v1/market-data/{id}/candles/{sec}/{from}-{to}, but the public REST surface is not reachable for candle data."
    ),
    "nado": (
        "Gateway /v1/query type=candlesticks (or any historical aggregate variant) rejects with 'unknown variant'. No public OHLCV endpoint found on gateway/indexer."
    ),
}


def has_native_candles(exchange: str) -> bool:
    ex = str(exchange or "").strip().lower()
    return ex in FETCHERS or ex == "ondoperps"


def fetch_for_exchange(exchange: str, symbol: str, tf: str, limit: int = 300, *, account: str = "") -> List[Dict[str, Any]]:
    return _read.fetch_for_exchange(exchange, symbol, tf, limit, account=account,
                                    fetchers=FETCHERS, unsupported_reasons=UNSUPPORTED_NATIVE_CANDLES)


def handle_candles_operation(exchange_name: str, account: str, request: Dict[str, Any]):
    return _read.handle_candles_operation(
        exchange_name, account, request, read=fetch_for_exchange, timeframes=SUPPORTED_TFS,
        normalize=_normalize_candle_time_units, make_failure=make_failure, make_success=make_success,
    )
