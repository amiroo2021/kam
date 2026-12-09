"""Reya exchange agent for the /trade wizard.

Credentials (``.env`` / environment) — do not modify:
  ``REYA_<ALIAS>_PUBLIC``   owner wallet address (queries)
  ``REYA_<ALIAS>_PRIVATE``  signer private key (EIP-712 writes)

Official docs: https://docs.reya.xyz/
Official SDK:  https://github.com/Reya-Labs/reya-python-sdk

The published SDK requires Python >=3.12. This host runs 3.11, so the
agent talks to the same REST surface (``https://api.reya.xyz/v2``) and
reproduces the SDK's EIP-712 Order / OrderCancel / MassCancel envelopes
with ``eth_account`` (already a KAM dependency). Signing field order,
domain, chain id 1729, dex id 2 and OrdersGateway proxy match
``sdk/reya_rest_api/auth/signatures.py`` + ``config.py`` of
reya-python-sdk 3.7.3.1.

PUBLIC is the owner wallet (data queries). PRIVATE is the signer. They
need not be the same address — Reya allows a signer to trade on behalf
of an owner. Account IDs are resolved via
``GET /v2/wallet/{owner}/accounts`` (MAINPERP).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from eth_account import Account
from eth_account.messages import encode_typed_data

from plugins.trade.ladder_math import allocate_ladder_sizes, build_ladder_prices_linear

from ..canonical import (
    CanonicalCancelGroupResult,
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
    make_failure,
    make_success,
    normalize_balance,
    sanitize_error_message,
)

logger = logging.getLogger(__name__)

name = "reya"

API_BASE = "https://api.reya.xyz/v2"
CHAIN_ID = 1729
DEX_ID = 2
ORDERS_GATEWAY = "0xfc8c96be87da63cecddbf54abfa7b13ee8044739"
DEFAULT_DEADLINE_S = 60
PERPETUAL_LIFETIME = 0
API_TIMEOUT = 25
LADDER_CHILD_PAUSE_SECONDS = 1.0
RATE_LIMIT_SAFETY_BUFFER_S = 0.25
RATE_LIMIT_MAX_RETRIES = 8
REJECT_MAX_RETRIES = 2
# Official Standard-tier resting caps (docs.reya.xyz rate-limits).
# Market Maker is 300 / 1,500; we assume Standard until told otherwise.
STANDARD_RESTING_PER_MARKET = 50
STANDARD_RESTING_ACCOUNT = 200
HARD_STOP_CODES = {
    "OPEN_ORDER_COUNT_EXCEEDED_ERROR",
    "OPEN_ORDER_NOTIONAL_EXCEEDED_ERROR",
    "PRICE_QTY_BOUNDS_ERROR",
    "INPUT_VALIDATION_ERROR",
}

_ALIAS_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_USER_AGENT = "kam-reya-agent/1.0"

# On-chain OrderDetails.orderType / timeInForce (SDK IntEnum).
_OT_LIMIT, _OT_SL, _OT_TP = 0, 1, 2
_TIF_GTC, _TIF_IOC, _TIF_GTT = 0, 1, 2
FULL_POSITION_STOP_SENTINEL = (1 << 255) - 1

_ORDER_DETAILS_TYPE = [
    {"name": "accountId", "type": "uint128"},
    {"name": "marketId", "type": "uint128"},
    {"name": "exchangeId", "type": "uint128"},
    {"name": "orderType", "type": "uint8"},
    {"name": "quantity", "type": "int256"},
    {"name": "limitPrice", "type": "uint256"},
    {"name": "triggerPrice", "type": "uint256"},
    {"name": "timeInForce", "type": "uint8"},
    {"name": "clientOrderId", "type": "uint64"},
    {"name": "reduceOnly", "type": "bool"},
    {"name": "postOnly", "type": "bool"},
    {"name": "expiresAfter", "type": "uint256"},
    {"name": "signer", "type": "address"},
    {"name": "nonce", "type": "uint256"},
]

_markets_cache: Dict[str, Any] = {"ts": 0.0, "by_symbol": {}, "by_display": {}}
_CACHE_TTL = 60.0
_nonce_lock = threading.Lock()
_nonces: Dict[str, int] = {}

# ── universal progress capability (Phase C) ──
AGENT_LADDER_PROGRESS_MODE = "sequential"
AGENT_LADDER_VERIFY_MODE = "ack"


def _emit_progress_entry(request: Dict[str, Any], **payload: Any) -> None:
    """Safe emit into the shared progress contract.  Never raises."""
    cb = request.get("on_progress")
    if not callable(cb):
        return
    try:
        cb(payload)
    except Exception:
        pass



# ---------------------------------------------------------------------------
# Env / credentials
# ---------------------------------------------------------------------------


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def _load_dotenv(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}
    values: Dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip().upper()] = value.strip().strip('"').strip("'")
    return values


def _env() -> Dict[str, str]:
    values = _load_dotenv(_hermes_home() / ".env")
    values.update(_load_dotenv(Path("/root/.hermes/.env")))
    for key, value in os.environ.items():
        values[key.upper()] = value
    return values


def list_accounts() -> List[str]:
    env = _env()
    found: set[str] = set()
    for key in env:
        m = re.fullmatch(r"REYA_(.+)_PUBLIC", key)
        if not m or not _ALIAS_RE.match(m.group(1)):
            continue
        alias = m.group(1)
        pub = (env.get(f"REYA_{alias}_PUBLIC") or "").strip()
        priv = (env.get(f"REYA_{alias}_PRIVATE") or "").strip()
        if pub.startswith("0x") and len(pub) == 42 and priv:
            found.add(alias.lower())
    return sorted(found)


def _credentials(account: str) -> Optional[Dict[str, str]]:
    alias = str(account or "").strip().upper()
    if not _ALIAS_RE.match(alias):
        return None
    env = _env()
    pub = (env.get(f"REYA_{alias}_PUBLIC") or "").strip()
    priv = (env.get(f"REYA_{alias}_PRIVATE") or "").strip()
    if not (pub.startswith("0x") and len(pub) == 42 and priv):
        return None
    if not priv.startswith("0x"):
        priv = "0x" + priv
    try:
        signer = Account.from_key(priv).address
    except Exception:
        return None
    return {
        "account": alias.lower(),
        "owner": pub,
        "private_key": priv,
        "signer": signer,
    }


def capabilities() -> List[str]:
    return [
        "balance",
        "positions_orders",
        "positions_management",
        "new_order",
        "ladder",
        "cancel_orders",
        "cancel_order_group",
        "set_tp",
        "set_sl",
        "close_position",
        "resolve_instrument",
        "list_instruments",
        "market_price",
        "get_tickers",
    ]


# ---------------------------------------------------------------------------
# HTTP (unsigned reads)
# ---------------------------------------------------------------------------


class ReyaApiError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", http_status: int = 0,
                 retry_after_ms: Optional[int] = None, body: str = "", ambiguous: bool = False):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.retry_after_ms = retry_after_ms
        self.body = body
        self.ambiguous = ambiguous

    @property
    def is_rate_limited(self) -> bool:
        blob = f"{self.code} {self.body} {self}".upper()
        return "RATE_LIMITED" in blob or self.http_status == 429


def _parse_error_body(raw: str) -> Dict[str, Any]:
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _get(path: str) -> Any:
    url = API_BASE + path
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:800]
        parsed = _parse_error_body(body)
        raise ReyaApiError(
            f"Reya GET {path} HTTP {exc.code}: {body}",
            code=str(parsed.get("error") or ""),
            http_status=exc.code,
            retry_after_ms=_retry_after_ms(parsed, exc),
            body=body,
        ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise ReyaApiError(f"Reya GET {path} failed: {exc}", ambiguous=True) from exc


def _post(path: str, payload: Mapping[str, Any]) -> Any:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        API_BASE + path,
        data=data,
        method="POST",
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
            raw = resp.read().decode()
            parsed = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:800]
        parsed = _parse_error_body(body)
        raise ReyaApiError(
            f"Reya POST {path} HTTP {exc.code}: {body}",
            code=str(parsed.get("error") or ""),
            http_status=exc.code,
            retry_after_ms=_retry_after_ms(parsed, exc),
            body=body,
        ) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise ReyaApiError(f"Reya POST {path} failed: {exc}", ambiguous=True) from exc
    if isinstance(parsed, dict) and parsed.get("error"):
        raise ReyaApiError(
            f"Reya POST {path}: {parsed.get('error')}",
            code=str(parsed.get("error") or ""),
            retry_after_ms=_retry_after_ms(parsed, None),
            body=json.dumps(parsed)[:800],
        )
    return parsed


def _retry_after_ms(parsed: Mapping[str, Any], exc: Any) -> Optional[int]:
    for key in ("retryAfterMs", "retry_after_ms", "retryAfter"):
        if parsed.get(key) not in (None, ""):
            try:
                return int(parsed[key])
            except (TypeError, ValueError):
                pass
    headers = getattr(exc, "headers", None) if exc is not None else None
    if headers:
        raw = headers.get("Retry-After")
        if raw:
            try:
                val = float(raw)
                return int(val * 1000) if val < 1000 else int(val)
            except (TypeError, ValueError):
                pass
    return None


def _sleep_rate_limit(err: ReyaApiError) -> None:
    ms = err.retry_after_ms if err.retry_after_ms is not None else 1000
    time.sleep(max(0.0, (ms / 1000.0) + RATE_LIMIT_SAFETY_BUFFER_S))


def _as_rows(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in ("data", "orders", "openOrders", "items", "results"):
            val = payload.get(key)
            if isinstance(val, list):
                return [row for row in val if isinstance(row, dict)]
        if any(k in payload for k in ("orderId", "order_id", "id", "symbol")):
            return [payload]
    return []


def _redact(text: str, creds: Optional[Mapping[str, str]] = None) -> str:
    rendered = sanitize_error_message(str(text or ""))
    secrets = []
    if creds:
        secrets.extend([creds.get("private_key") or "", creds.get("signer") or ""])
    for secret in secrets:
        if secret and len(secret) >= 8:
            rendered = rendered.replace(secret, "***")
    rendered = re.sub(r"0x[0-9a-fA-F]{64}", "0x***", rendered)
    return rendered


# ---------------------------------------------------------------------------
# Markets
# ---------------------------------------------------------------------------


def _display_symbol(native: str) -> str:
    s = str(native or "").upper()
    for suffix in ("RUSDPERP", "USDCPERP", "USDPERP", "PERP"):
        if s.endswith(suffix) and len(s) > len(suffix):
            return s[: -len(suffix)]
    return s


def _markets(force: bool = False) -> Dict[str, Dict[str, Any]]:
    now = time.time()
    if not force and _markets_cache["by_symbol"] and now - _markets_cache["ts"] < _CACHE_TTL:
        return _markets_cache["by_symbol"]
    defs = _get("/perpMarketDefinitions") or []
    summaries = {str(row.get("symbol")): row for row in (_get("/perpMarkets/summary") or [])}
    by_symbol: Dict[str, Dict[str, Any]] = {}
    by_display: Dict[str, str] = {}
    for row in defs:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "")
        if not symbol:
            continue
        merged = dict(row)
        merged.update(summaries.get(symbol) or {})
        by_symbol[symbol] = merged
        display = _display_symbol(symbol)
        by_display.setdefault(display, symbol)
        by_display.setdefault(symbol, symbol)
    _markets_cache["ts"] = now
    _markets_cache["by_symbol"] = by_symbol
    _markets_cache["by_display"] = by_display
    return by_symbol


def _resolve_market(requested: str) -> Optional[Dict[str, Any]]:
    raw = str(requested or "").strip().upper().replace("/", "").replace("-", "").replace("_", "")
    if not raw:
        return None
    markets = _markets()
    if raw in markets:
        return markets[raw]
    display_map: Dict[str, str] = _markets_cache["by_display"]
    native = display_map.get(raw)
    if native and native in markets:
        return markets[native]
    # BTCUSD / ETHUSD style
    for suffix in ("RUSDPERP", "USDPERP"):
        candidate = raw + suffix if not raw.endswith("PERP") else raw
        if candidate in markets:
            return markets[candidate]
    return None


def _quantize(value: Decimal, increment: Decimal, rounding=ROUND_DOWN) -> Decimal:
    if increment <= 0:
        return value
    units = (value / increment).to_integral_value(rounding=rounding)
    return units * increment


def _money(value: Any) -> str:
    return str(Decimal(str(value or "0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# Account resolution
# ---------------------------------------------------------------------------


def _main_perp(creds):
    # Credentials are resolved afresh per operation. Pin read and write targeting
    # to one wallet catalog for this request, never to a process-wide default.
    if "_main_perp" in creds:
        return creds["_main_perp"]
    rows = _get(f"/wallet/{creds['owner']}/accounts") or []
    matches = [row for row in rows if str(row.get("type") or "").upper() == "MAINPERP"]
    native = str(matches[0].get("accountId")) if len(matches) == 1 else ""
    if not native.isascii() or not native.isdecimal():
        raise RuntimeError("Reya did not identify one MAINPERP account for this wallet.")
    result = int(native), len(rows) == 1
    creds["_main_perp"] = result
    return result


def _perp_account_id(creds):
    return _main_perp(creds)[0]


def _wallet_book_rows(creds, endpoint):
    rows = _as_rows(_get(f"/wallet/{creds['owner']}/{endpoint}"))
    if not rows:
        return rows
    selected, sole = _main_perp(creds)
    result = []
    for row in rows:
        native = row.get("accountId", row.get("account_id"))
        if native is None and not sole:
            raise RuntimeError("Cannot attribute Reya wallet row to a margin account.")
        if native is None or str(native) == str(selected):
            result.append(row)
    return result


def _selected_account_row(rows, account_id):
    matches = [row for row in rows if str(row.get("accountId")) == str(account_id)]
    if len(matches) != 1:
        raise RuntimeError("Reya response did not uniquely identify the selected MAINPERP account.")
    return matches[0]


def _next_nonce(signer: str) -> int:
    key = signer.lower()
    with _nonce_lock:
        current = int(time.time() * 1_000_000)
        last = _nonces.get(key, 0)
        nonce = max(current, last + 1)
        _nonces[key] = nonce
        return nonce


# ---------------------------------------------------------------------------
# EIP-712 signing (official SDK envelopes)
# ---------------------------------------------------------------------------


def _scale_e18(value: Decimal) -> int:
    return int(Decimal(str(value)) * (10 ** 18))


def _hex_sig(sig_hex: str) -> str:
    return sig_hex if sig_hex.startswith("0x") else f"0x{sig_hex}"


def _domain() -> Dict[str, Any]:
    return {"name": "Reya", "version": "1", "verifyingContract": ORDERS_GATEWAY}


def _sign_typed(private_key: str, types: Dict[str, Any], message: Dict[str, Any]) -> str:
    encoded = encode_typed_data(full_message={
        "types": {"EIP712Domain": [
            {"name": "name", "type": "string"},
            {"name": "version", "type": "string"},
            {"name": "verifyingContract", "type": "address"},
        ], **types},
        "primaryType": next(iter(types)),
        "domain": _domain(),
        "message": message,
    })
    signed = Account.from_key(private_key).sign_message(encoded)
    return _hex_sig(signed.signature.hex())


def _sign_order(
    creds: Mapping[str, str],
    *,
    account_id: int,
    market_id: int,
    order_type: int,
    is_buy: bool,
    qty: Decimal,
    limit_price: Decimal,
    trigger_price: Decimal,
    time_in_force: int,
    reduce_only: bool,
    post_only: bool,
    expires_after: int,
    nonce: int,
    deadline: int,
) -> str:
    if qty < 0:
        raise ValueError("qty must be unsigned")
    is_trigger = order_type in (_OT_SL, _OT_TP)
    if is_trigger:
        scaled_qty = FULL_POSITION_STOP_SENTINEL if is_buy else -FULL_POSITION_STOP_SENTINEL
    else:
        scaled_qty = _scale_e18(qty if is_buy else -qty)
    types = {
        "Order": [
            {"name": "verifyingChainId", "type": "uint256"},
            {"name": "deadline", "type": "uint256"},
            {"name": "order", "type": "OrderDetails"},
        ],
        "OrderDetails": _ORDER_DETAILS_TYPE,
    }
    message = {
        "verifyingChainId": CHAIN_ID,
        "deadline": deadline,
        "order": {
            "accountId": account_id,
            "marketId": market_id,
            "exchangeId": DEX_ID,
            "orderType": order_type,
            "quantity": scaled_qty,
            "limitPrice": _scale_e18(limit_price),
            "triggerPrice": _scale_e18(trigger_price),
            "timeInForce": time_in_force,
            "clientOrderId": 0,
            "reduceOnly": reduce_only,
            "postOnly": post_only,
            "expiresAfter": expires_after,
            "signer": creds["signer"],
            "nonce": nonce,
        },
    }
    return _sign_typed(creds["private_key"], types, message)


def _sign_cancel(creds: Mapping[str, str], *, account_id: int, market_id: int,
                 order_id: int, nonce: int, deadline: int) -> str:
    types = {
        "OrderCancel": [
            {"name": "verifyingChainId", "type": "uint64"},
            {"name": "deadline", "type": "uint64"},
            {"name": "cancel", "type": "OrderCancelDetails"},
        ],
        "OrderCancelDetails": [
            {"name": "accountId", "type": "uint64"},
            {"name": "marketId", "type": "uint64"},
            {"name": "orderId", "type": "uint64"},
            {"name": "clOrdId", "type": "uint64"},
            {"name": "nonce", "type": "uint64"},
        ],
    }
    message = {
        "verifyingChainId": CHAIN_ID,
        "deadline": deadline,
        "cancel": {
            "accountId": account_id,
            "marketId": market_id,
            "orderId": order_id,
            "clOrdId": 0,
            "nonce": nonce,
        },
    }
    return _sign_typed(creds["private_key"], types, message)


def _sign_mass_cancel(creds: Mapping[str, str], *, account_id: int, market_id: int,
                      nonce: int, deadline: int) -> str:
    types = {
        "MassCancel": [
            {"name": "verifyingChainId", "type": "uint64"},
            {"name": "deadline", "type": "uint64"},
            {"name": "massCancel", "type": "MassCancelDetails"},
        ],
        "MassCancelDetails": [
            {"name": "accountId", "type": "uint64"},
            {"name": "marketId", "type": "uint64"},
            {"name": "nonce", "type": "uint64"},
        ],
    }
    message = {
        "verifyingChainId": CHAIN_ID,
        "deadline": deadline,
        "massCancel": {
            "accountId": account_id,
            "marketId": market_id,
            "nonce": nonce,
        },
    }
    return _sign_typed(creds["private_key"], types, message)


def _wire_price(price: Decimal) -> str:
    return format(price, "f")


def _create_limit(
    creds: Mapping[str, str],
    *,
    symbol: str,
    market_id: int,
    account_id: int,
    is_buy: bool,
    qty: Decimal,
    limit_px: Decimal,
    tif: str,
    reduce_only: bool = False,
    post_only: bool = False,
) -> Any:
    tif_u = tif.upper()
    tif_int = {"GTC": _TIF_GTC, "IOC": _TIF_IOC, "GTT": _TIF_GTT}[tif_u]
    is_ioc = tif_u == "IOC"
    if reduce_only and not is_ioc:
        raise ValueError("reduce_only is only supported on perp IOC orders")
    reduce_only_signed = bool(reduce_only) if is_ioc else False
    deadline = int(time.time()) + DEFAULT_DEADLINE_S
    nonce = _next_nonce(creds["signer"])
    signature = _sign_order(
        creds, account_id=account_id, market_id=market_id, order_type=_OT_LIMIT,
        is_buy=is_buy, qty=qty, limit_price=limit_px, trigger_price=Decimal("0"),
        time_in_force=tif_int, reduce_only=reduce_only_signed, post_only=post_only,
        expires_after=PERPETUAL_LIFETIME, nonce=nonce, deadline=deadline,
    )
    payload: Dict[str, Any] = {
        "accountId": account_id,
        "symbol": symbol,
        "exchangeId": DEX_ID,
        "isBuy": is_buy,
        "limitPx": _wire_price(limit_px),
        "qty": format(qty, "f"),
        "orderType": "LIMIT",
        "timeInForce": tif_u,
        "postOnly": post_only,
        "signature": signature,
        "nonce": str(nonce),
        "signerWallet": creds["signer"],
        "deadline": deadline,
    }
    if is_ioc:
        payload["reduceOnly"] = reduce_only_signed
    return _post("/createOrder", payload)


def _create_trigger(
    creds: Mapping[str, str],
    *,
    symbol: str,
    market_id: int,
    account_id: int,
    is_buy: bool,
    trigger_px: Decimal,
    limit_px: Decimal,
    kind: str,
) -> Any:
    order_type = _OT_TP if kind == "tp" else _OT_SL
    order_type_name = "TAKE_PROFIT" if kind == "tp" else "STOP_LOSS"
    deadline = int(time.time()) + DEFAULT_DEADLINE_S
    nonce = _next_nonce(creds["signer"])
    signature = _sign_order(
        creds, account_id=account_id, market_id=market_id, order_type=order_type,
        is_buy=is_buy, qty=Decimal("0"), limit_price=limit_px, trigger_price=trigger_px,
        time_in_force=_TIF_GTC, reduce_only=False, post_only=False,
        expires_after=PERPETUAL_LIFETIME, nonce=nonce, deadline=deadline,
    )
    payload = {
        "accountId": account_id,
        "symbol": symbol,
        "exchangeId": DEX_ID,
        "isBuy": is_buy,
        "limitPx": _wire_price(limit_px),
        "triggerPx": _wire_price(trigger_px),
        "orderType": order_type_name,
        "timeInForce": "GTC",
        "signature": signature,
        "nonce": str(nonce),
        "signerWallet": creds["signer"],
        "deadline": deadline,
    }
    return _post("/createOrder", payload)


def _cancel_one(creds: Mapping[str, str], *, symbol: str, market_id: int,
                account_id: int, order_id: str) -> Any:
    deadline = int(time.time()) + DEFAULT_DEADLINE_S
    nonce = _next_nonce(creds["signer"])
    signature = _sign_cancel(
        creds, account_id=account_id, market_id=market_id,
        order_id=int(order_id), nonce=nonce, deadline=deadline,
    )
    return _post("/cancelOrder", {
        "symbol": symbol,
        "accountId": account_id,
        "orderId": str(order_id),
        "signature": signature,
        "nonce": str(nonce),
        "deadline": deadline,
    })


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def _need_creds(account: str, operation: str) -> Tuple[Optional[Dict[str, str]], Optional[CanonicalResponse]]:
    creds = _credentials(account)
    if creds:
        return creds, None
    return None, make_failure(
        operation=operation, exchange=name, account=account,
        code="ACCOUNT_NOT_FOUND",
        message="Set REYA_<account>_PUBLIC (owner wallet) and REYA_<account>_PRIVATE (signer key).",
    )


def _instrument_from_market(requested: str, market: Mapping[str, Any]) -> CanonicalInstrument:
    native = str(market.get("symbol") or requested)
    display = _display_symbol(native)
    return CanonicalInstrument(
        requested_symbol=str(requested),
        symbol=display,
        display_name=display,
        native_symbol=native,
        display_symbol=display,
        base=display,
        quote="RUSD",
        market_type="perp",
        price_increment=str(market.get("tickSize") or "") or None,
        size_increment=str(market.get("qtyStepSize") or "") or None,
        minimum_size=str(market.get("minOrderQty") or "") or None,
    )


def _balance(account: str) -> CanonicalResponse:
    creds, err = _need_creds(account, "balance")
    if err:
        return err
    assert creds is not None
    try:
        rows = _as_rows(_get(f"/wallet/{creds['owner']}/accountBalances"))
        summaries = _as_rows(_get(f"/wallet/{creds['owner']}/accountSummaries"))
        perp_id = _perp_account_id(creds)
        chosen = _selected_account_row(rows, perp_id)
        summary_row = _selected_account_row(summaries, perp_id) if summaries else None
        # realBalance = collateral (no haircut, no uPnL).
        # equity = display value. freeCollateral = marginBalance − IM:
        # available trading margin, NOT a withdrawal limit (official margin-system.md).
        collateral = (chosen or {}).get("realBalance") or "0"
        unit = str((chosen or {}).get("asset") or "RUSD")
        equity = str((summary_row or {}).get("equity") or collateral)
        free = str((summary_row or {}).get("freeCollateral") or "")
        im = str((summary_row or {}).get("initialMarginRequirement") or "")
        summary = CanonicalPortfolioSummary(
            account_value=_money(equity),
            withdrawable="",
            margin_used=_money(im) if im else "",
            total_position_value="",
            unit=unit,
        )
        return make_success(
            operation="balance", exchange=name, account=creds["account"],
            balance=normalize_balance(_money(collateral), unit),
            portfolio_summary=summary,
            data={
                "account_id": perp_id,
                "owner": creds["owner"],
                "signer": creds["signer"],
                "real_balance": str(collateral),
                "balance_deprecated": str((chosen or {}).get("balanceDEPRECATED") or ""),
                "equity": equity,
                "free_collateral": free,
                "initial_margin_requirement": im,
                "unrealized_pnl": str((summary_row or {}).get("unrealizedPnl") or ""),
            },
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="balance", exchange=name, account=creds["account"],
            code="BALANCE_UNAVAILABLE", message=_redact(str(exc), creds),
        )


def _order_id(row: Mapping[str, Any]) -> str:
    return str(row.get("orderId") or row.get("order_id") or row.get("id") or "").strip()


def _order_is_buy(row: Mapping[str, Any]) -> bool:
    """Reya orders use Side B=buy / A=sell. isBuy is often present-but-null."""
    raw = row.get("side") or row.get("direction")
    if raw not in (None, ""):
        token = str(raw).strip().upper()
        if token in {"A", "SELL", "SHORT", "ASK"}:
            return False
        if token in {"B", "BUY", "LONG", "BID"}:
            return True
    for key in ("isBuy", "is_buy"):
        if key in row and row.get(key) is not None:
            return bool(row.get(key))
    return str(raw or "").strip().lower() in {"buy", "long", "bid"}


def _order_qty(row: Mapping[str, Any]) -> Decimal:
    for key in ("remainingQty", "remainingQuantity", "qty", "quantity", "size", "originalQty"):
        if row.get(key) not in (None, ""):
            try:
                return abs(Decimal(str(row.get(key))))
            except Exception:
                continue
    return Decimal("0")


def _order_price(row: Mapping[str, Any]) -> Decimal:
    for key in ("limitPx", "limitPrice", "price", "triggerPx", "triggerPrice"):
        if row.get(key) not in (None, ""):
            try:
                return Decimal(str(row.get(key)))
            except Exception:
                continue
    return Decimal("0")


def _order_symbol(row: Mapping[str, Any]) -> str:
    return str(row.get("symbol") or row.get("market") or "").strip()


def _open_order_rows(creds: Mapping[str, str]) -> List[Dict[str, Any]]:
    return _wallet_book_rows(creds, "openOrders")


def _pending_order_dicts(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for row in rows:
        oid = _order_id(row)
        native = _order_symbol(row)
        if not oid or not native:
            continue
        is_buy = _order_is_buy(row)
        out.append({
            "order_id": oid,
            "symbol": _display_symbol(native),
            "exchange_instrument": native,
            "side": "buy" if is_buy else "sell",
            "order_type": str(row.get("orderType") or row.get("type") or "LIMIT"),
            "status": str(row.get("status") or row.get("state") or ""),
            "account_id": str(row.get("accountId") or row.get("account_id") or ""),
            "size": format(_order_qty(row), "f"),
            "price": format(_order_price(row), "f"),
        })
    return out


def _position_is_long(row: Mapping[str, Any]) -> bool:
    """Reya Position.side is B=long / A=short; qty is unsigned."""
    raw = row.get("side")
    if raw not in (None, ""):
        token = str(raw).strip().upper()
        if token in {"A", "SELL", "SHORT", "ASK"}:
            return False
        if token in {"B", "BUY", "LONG", "BID"}:
            return True
    if "isBuy" in row:
        return bool(row.get("isBuy"))
    try:
        return Decimal(str(row.get("qty") or row.get("quantity") or row.get("size") or "0")) >= 0
    except Exception:
        return True


def _display_entry_price(raw: Any, tick: Decimal) -> str:
    text = str(raw or "").strip()
    if not text:
        return "0"
    try:
        px = Decimal(text)
    except Exception:
        return text
    if tick > 0:
        px = _quantize(px, tick, ROUND_HALF_UP)
    rendered = format(px, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".") or "0"
    return rendered


def _position_unrealized_pnl(
    row: Mapping[str, Any],
    market: Mapping[str, Any],
    qty: Decimal,
    is_long: bool,
) -> Optional[str]:
    """Per-position uPnL. Position rows have no unrealizedPnl; compute from mark.

    Reya perp quote is rUSD with contract multiplier 1. Missing mark/entry → None
    (wizard shows —). Never default to 0.
    """
    for key in ("unrealizedPnl", "unrealizedPnlUsd", "pnl"):
        raw = row.get(key)
        if raw not in (None, ""):
            return str(raw)
    raw_entry = row.get("avgEntryPrice") or row.get("entryPrice")
    raw_mark = market.get("markPrice") or row.get("markPrice")
    if raw_entry in (None, "") or raw_mark in (None, ""):
        return None
    try:
        entry = Decimal(str(raw_entry))
        mark = Decimal(str(raw_mark))
    except Exception:
        return None
    if entry <= 0 or mark <= 0 or qty <= 0:
        return None
    pnl = (mark - entry) * qty if is_long else (entry - mark) * qty
    return format(pnl, "f")


def _order_classification(row: Mapping[str, Any]) -> Tuple[str, str]:
    kind = str(row.get("orderType") or row.get("type") or "LIMIT").upper()
    if "TAKE_PROFIT" in kind or kind == "TP":
        return "take_profit", "TAKE PROFIT"
    if "STOP" in kind:
        return "stop_loss", "STOP LOSS"
    return "entry_limit", "LIMIT"


def _positions_orders(account: str, operation: str = "positions_orders") -> CanonicalResponse:
    creds, err = _need_creds(account, operation)
    if err:
        return err
    assert creds is not None
    try:
        raw_positions = _wallet_book_rows(creds, "positions")
        raw_orders = _open_order_rows(creds)
        positions: List[CanonicalPosition] = []
        for row in raw_positions:
            qty = Decimal(str(row.get("qty") or row.get("quantity") or row.get("size") or "0"))
            if qty == 0:
                continue
            native = _order_symbol(row) or str(row.get("symbol") or "")
            display = _display_symbol(native)
            side = "long" if _position_is_long(row) else "short"
            market = _resolve_market(native) or {}
            tick = Decimal(str(market.get("tickSize") or "0.001"))
            raw_entry = row.get("avgEntryPrice") or row.get("entryPrice") or "0"
            tp = sl = None
            for order in raw_orders:
                if _order_symbol(order) != native:
                    continue
                cls, _ = _order_classification(order)
                px = str(order.get("triggerPx") or order.get("triggerPrice") or "")
                if cls == "take_profit" and px:
                    tp = px
                elif cls == "stop_loss" and px:
                    sl = px
            pnl = _position_unrealized_pnl(row, market, abs(qty), side == "long")
            mark = str(market.get("markPrice") or row.get("markPrice") or "") or None
            positions.append(CanonicalPosition(
                symbol=display,
                side=side,
                size=format(abs(qty), "f"),
                entry_price=_display_entry_price(raw_entry, tick),
                pnl="" if pnl is None else pnl,
                tp=tp, sl=sl,
                exchange_instrument=native,
                mark=mark,
            ))
        groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for row in raw_orders:
            native = _order_symbol(row)
            display = _display_symbol(native)
            side = "buy" if _order_is_buy(row) else "sell"
            cls, _ = _order_classification(row)
            groups.setdefault((display, side, cls), []).append(row)
        order_groups: List[CanonicalOrderGroup] = []
        for (symbol, side, cls), rows in groups.items():
            sizes = [_order_qty(x) for x in rows]
            prices = [_order_price(x) for x in rows]
            total = sum(sizes, Decimal("0"))
            weighted = sum((s * p for s, p in zip(sizes, prices)), Decimal("0"))
            disp = "TAKE PROFIT" if cls == "take_profit" else "STOP LOSS" if cls == "stop_loss" else "LIMIT"
            order_groups.append(CanonicalOrderGroup(
                symbol=symbol, side=side, order_count=len(rows),
                total_size=format(total, "f"),
                vwap=format(weighted / total if total else Decimal("0"), "f"),
                min_price=format(min(prices) if prices else Decimal("0"), "f"),
                max_price=format(max(prices) if prices else Decimal("0"), "f"),
                classification=cls, display_type=disp,
                reduce_only=any(bool(x.get("reduceOnly")) for x in rows),
                order_ids=[_order_id(x) for x in rows if _order_id(x)],
                exchange_instrument=_order_symbol(rows[0]),
            ))
        pending = _pending_order_dicts(raw_orders)
        return make_success(
            operation=operation, exchange=name, account=creds["account"],
            positions=positions, order_groups=order_groups,
            open_order_count=len(raw_orders),
            data={"pending_orders": pending},
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation=operation, exchange=name, account=creds["account"],
            code="POSITIONS_ORDERS_UNAVAILABLE", message=_redact(str(exc), creds),
        )


def _list_instruments(account: str) -> CanonicalResponse:
    creds, err = _need_creds(account, "list_instruments")
    if err:
        return err
    assert creds is not None
    try:
        markets = _markets(force=True)
        instruments = [_instrument_from_market(sym, m) for sym, m in sorted(markets.items())]
        return make_success(
            operation="list_instruments", exchange=name, account=creds["account"],
            data={"instruments": [i.to_dict() for i in instruments], "count": len(instruments)},
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="list_instruments", exchange=name, account=creds["account"],
            code="METADATA_UNAVAILABLE", message=_redact(str(exc), creds),
        )


def _resolve_instrument(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    creds, err = _need_creds(account, "resolve_instrument")
    if err:
        return err
    assert creds is not None
    requested = str(request.get("symbol") or "")
    market = _resolve_market(requested)
    if not market:
        return make_failure(
            operation="resolve_instrument", exchange=name, account=creds["account"],
            code="UNKNOWN_INSTRUMENT", message=f"Unknown Reya market '{requested}'.",
        )
    return make_success(
        operation="resolve_instrument", exchange=name, account=creds["account"],
        instrument=_instrument_from_market(requested, market),
    )


def _market_price(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    creds, err = _need_creds(account, "market_price")
    if err:
        return err
    assert creds is not None
    requested = str(request.get("symbol") or "")
    market = _resolve_market(requested)
    if not market:
        return make_failure(
            operation="market_price", exchange=name, account=creds["account"],
            code="UNKNOWN_INSTRUMENT", message=f"Unknown Reya market '{requested}'.",
        )
    inst = _instrument_from_market(requested, market)
    mark = str(market.get("markPrice") or market.get("oraclePrice") or "") or None
    return make_success(
        operation="market_price", exchange=name, account=creds["account"],
        market_price=CanonicalMarketPrice(
            requested_symbol=requested, market=inst.native_symbol or inst.symbol,
            symbol=inst.symbol, display_name=inst.display_name,
            native_symbol=inst.native_symbol, display_symbol=inst.display_symbol,
            base=inst.base, quote=inst.quote, market_type=inst.market_type,
            price_increment=inst.price_increment, size_increment=inst.size_increment,
            minimum_size=inst.minimum_size, mark_price=mark, oracle_price=str(market.get("oraclePrice") or "") or None,
            price=mark, funding_rate=str(market.get("fundingRate") or "") or None,
            volume_24h_quote=str(market.get("volume24h") or "") or None,
            change_24h_pct=str(market.get("pxChange24h") or "") or None,
        ),
    )


def _get_tickers(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    creds, err = _need_creds(account, "get_tickers")
    if err:
        return err
    assert creds is not None
    symbols = request.get("symbols") or []
    if not isinstance(symbols, list):
        symbols = [symbols]
    tickers: Dict[str, CanonicalMarketPrice] = {}
    failed: List[str] = []
    for requested in symbols:
        market = _resolve_market(str(requested))
        if not market:
            failed.append(str(requested))
            continue
        mark = str(market.get("markPrice") or "") or None
        display = _display_symbol(str(market.get("symbol")))
        inst = _instrument_from_market(str(requested), market)
        tickers[display] = CanonicalMarketPrice(
            requested_symbol=str(requested), market=inst.native_symbol or display,
            symbol=display, native_symbol=inst.native_symbol, mark_price=mark, price=mark,
        )
    return make_success(
        operation="get_tickers", exchange=name, account=creds["account"],
        tickers_batch=CanonicalTickersBatch(
            tickers=tickers, failed_symbols=tuple(failed), refresh_status="ok", source="http",
        ),
    )


# ---------------------------------------------------------------------------
# Writes (implemented; not exercised live in tests)
# ---------------------------------------------------------------------------


def _new_order(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    creds, err = _need_creds(account, "new_order")
    if err:
        return err
    assert creds is not None
    side = str(request.get("side") or "").lower()
    size_raw = str(request.get("volume") or request.get("size") or "")
    price_raw = str(request.get("price") or "")
    order_type = str(request.get("order_type") or request.get("type") or "limit").lower()
    if side not in {"buy", "sell"} or not size_raw:
        return make_failure(
            operation="new_order", exchange=name, account=creds["account"],
            code="INVALID_REQUEST", message="Side (buy/sell) and volume are required.",
        )
    market = _resolve_market(str(request.get("symbol") or ""))
    if not market:
        return make_failure(
            operation="new_order", exchange=name, account=creds["account"],
            code="UNKNOWN_INSTRUMENT", message="Unknown Reya market.",
        )
    try:
        tick = Decimal(str(market.get("tickSize") or "0.001"))
        step = Decimal(str(market.get("qtyStepSize") or "0.001"))
        qty = _quantize(Decimal(size_raw), step)
        min_qty = _min_order_qty(market)
        if min_qty > 0 and qty < min_qty:
            return make_failure(
                operation="new_order", exchange=name, account=creds["account"],
                code="PRICE_QTY_BOUNDS_ERROR",
                message=f"Trade size below minimum. minOrderQty={min_qty}, qtyStepSize={step}.",
            )
        tif = "IOC" if order_type == "market" else "GTC"
        if order_type == "market":
            mark = Decimal(str(market.get("markPrice") or "0"))
            if mark <= 0:
                raise RuntimeError("mark price unavailable for market order")
            limit_px = _quantize(mark * (Decimal("1.01") if side == "buy" else Decimal("0.99")), tick, ROUND_HALF_UP)
        else:
            if not price_raw:
                return make_failure(
                    operation="new_order", exchange=name, account=creds["account"],
                    code="INVALID_REQUEST", message="Limit orders require a price.",
                )
            limit_px = _quantize(Decimal(price_raw), tick, ROUND_HALF_UP)
        account_id = _perp_account_id(creds)
        raw = _create_limit(
            creds, symbol=str(market["symbol"]), market_id=int(market["marketId"]),
            account_id=account_id, is_buy=(side == "buy"), qty=qty, limit_px=limit_px,
            tif=tif, reduce_only=bool(request.get("reduce_only")),
        )
        order_id = str((raw or {}).get("orderId") or (raw or {}).get("id") or "") or None
        result = CanonicalOrderResult(
            symbol=_display_symbol(str(market["symbol"])), side=side,
            order_type="market" if tif == "IOC" else "limit",
            requested_volume=size_raw, requested_price=price_raw or _wire_price(limit_px),
            submitted_volume=format(qty, "f"), submitted_price=_wire_price(limit_px),
            verified=bool(order_id), exchange_order_id=order_id,
        )
        return make_success(operation="new_order", exchange=name, account=creds["account"], order=result)
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="new_order", exchange=name, account=creds["account"],
            code="ORDER_FAILED", message=_redact(str(exc), creds),
        )


def _order_resting(creds: Mapping[str, str], *, native: str, is_buy: bool,
                   qty: Decimal, price: Decimal) -> bool:
    for row in _open_order_rows(creds):
        if _order_symbol(row) != native:
            continue
        if _order_is_buy(row) != is_buy:
            continue
        if abs(_order_qty(row) - qty) > Decimal("1e-12"):
            continue
        if abs(_order_price(row) - price) > Decimal("1e-12"):
            continue
        return True
    return False


def _submit_limit_resilient(
    creds: Mapping[str, str],
    *,
    symbol: str,
    market_id: int,
    account_id: int,
    is_buy: bool,
    qty: Decimal,
    limit_px: Decimal,
) -> Tuple[str, Optional[str]]:
    """Place one GTC limit. Returns (status, order_id).

    status: accepted | rejected | ambiguous | rate_limited_exhausted
    Always re-signs (fresh nonce/deadline) on each attempt.
    """
    rate_tries = 0
    reject_tries = 0
    while True:
        try:
            raw = _create_limit(
                creds, symbol=symbol, market_id=market_id, account_id=account_id,
                is_buy=is_buy, qty=qty, limit_px=limit_px, tif="GTC",
            )
            oid = str((raw or {}).get("orderId") or (raw or {}).get("id") or "") or None
            return "accepted", oid
        except ReyaApiError as err:
            if err.is_rate_limited:
                rate_tries += 1
                if rate_tries > RATE_LIMIT_MAX_RETRIES:
                    return "rate_limited_exhausted", None
                _sleep_rate_limit(err)
                continue
            if err.code in HARD_STOP_CODES:
                return "rejected", None
            if err.ambiguous:
                if _order_resting(creds, native=symbol, is_buy=is_buy, qty=qty, price=limit_px):
                    return "accepted", None
                return "ambiguous", None
            reject_tries += 1
            if reject_tries > REJECT_MAX_RETRIES:
                return "rejected", None
            continue


def _min_order_qty(market: Mapping[str, Any]) -> Decimal:
    raw = market.get("minOrderQty") or market.get("qtyStepSize") or "0"
    try:
        return Decimal(str(raw))
    except Exception:
        return Decimal("0")


def _ladder_sizes_ok(total: Decimal, count: int, step: Decimal, min_qty: Decimal,
                     distribution: str) -> bool:
    try:
        sizes, _ = allocate_ladder_sizes(total, count, step, distribution)
    except ValueError:
        return False
    return bool(sizes) and all(s >= min_qty for s in sizes)


def _min_volume_for_count(count: int, step: Decimal, min_qty: Decimal,
                          distribution: str) -> Optional[Decimal]:
    lo = max(min_qty * count, step * count)
    hi = lo
    for _ in range(24):
        if _ladder_sizes_ok(hi, count, step, min_qty, distribution):
            break
        hi *= 2
    else:
        return None
    if not _ladder_sizes_ok(hi, count, step, min_qty, distribution):
        return None
    while hi - lo > step:
        mid = ((lo + hi) / 2).quantize(step)
        if mid <= lo:
            break
        if _ladder_sizes_ok(mid, count, step, min_qty, distribution):
            hi = mid
        else:
            lo = mid
    return hi


def _max_count_for_volume(total: Decimal, step: Decimal, min_qty: Decimal,
                          distribution: str, cap: int) -> int:
    best = 0
    for n in range(1, cap + 1):
        if _ladder_sizes_ok(total, n, step, min_qty, distribution):
            best = n
        elif best:
            break
    return best


def _resting_counts(creds: Mapping[str, str], native: str) -> Tuple[int, int]:
    rows = _open_order_rows(creds)
    total = 0
    market = 0
    for row in rows:
        cls, _ = _order_classification(row)
        if cls in {"take_profit", "stop_loss"}:
            continue
        total += 1
        if _order_symbol(row) == native:
            market += 1
    return market, total


def _ladder(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    creds, err = _need_creds(account, "ladder")
    if err:
        return err
    assert creds is not None
    side = str(request.get("side") or "").lower()
    market = _resolve_market(str(request.get("symbol") or ""))
    try:
        count = int(request.get("order_count") or 0)
        total = Decimal(str(request.get("total_volume")))
        start = Decimal(str(request.get("start_price")))
        end = Decimal(str(request.get("end_price")))

        # ── universal progress: initial ladder milestone ──
        t0 = time.monotonic()
        _emit_progress_entry(request,
            status="submitting", placed=0, total=count,
            symbol=market,
            submission_mode="sequential",
            unsubmitted=count,
            elapsed_seconds=0.0,
        )
    except Exception:
        return make_failure(
            operation="ladder", exchange=name, account=creds["account"],
            code="INVALID_REQUEST", message="order_count, total_volume, start_price and end_price are required.",
        )
    if not market or side not in {"buy", "sell"} or count < 1:
        return make_failure(
            operation="ladder", exchange=name, account=creds["account"],
            code="INVALID_REQUEST", message="Valid symbol, buy/sell side and order_count >= 1 required.",
        )
    try:
        tick = Decimal(str(market.get("tickSize") or "0.001"))
        step = Decimal(str(market.get("qtyStepSize") or "0.001"))
        min_qty = _min_order_qty(market)
        distribution = str(request.get("distribution") or "uniform")
        prices = build_ladder_prices_linear(start, end, count, tick)
        try:
            sizes, _allocated = allocate_ladder_sizes(total, count, step, distribution)
        except ValueError as exc:
            return make_failure(
                operation="ladder", exchange=name, account=creds["account"],
                code="LADDER_MIN_SIZE",
                message=f"Cannot allocate {count} children from {total} with increment {step} ({exc}).",
            )
        undersized = [s for s in sizes if s < min_qty]
        if undersized:
            need = _min_volume_for_count(count, step, min_qty, distribution)
            max_n = _max_count_for_volume(total, step, min_qty, distribution, count)
            return make_failure(
                operation="ladder", exchange=name, account=creds["account"],
                code="LADDER_MIN_SIZE",
                message=(
                    f"Every child must be ≥ {min_qty} (minOrderQty); step {step}. "
                    f"Smallest planned child is {min(undersized)}. "
                    f"Minimum volume for {count} {distribution} orders: {need}. "
                    f"Maximum orders for volume {total}: {max_n}."
                ),
                data={"min_order_qty": str(min_qty), "qty_step": str(step),
                      "min_volume": str(need or ""), "max_order_count": max_n},
            )
        native = str(market["symbol"])
        market_resting, account_resting = _resting_counts(creds, native)
        market_room = max(0, STANDARD_RESTING_PER_MARKET - market_resting)
        account_room = max(0, STANDARD_RESTING_ACCOUNT - account_resting)
        room = min(market_room, account_room)
        if count > room:
            return make_failure(
                operation="ladder", exchange=name, account=creds["account"],
                code="OPEN_ORDER_COUNT_EXCEEDED_ERROR",
                message=(
                    f"Standard accounts may rest {STANDARD_RESTING_PER_MARKET} orders per market "
                    f"and {STANDARD_RESTING_ACCOUNT} across all markets. "
                    f"This market already has {market_resting} resting "
                    f"({account_resting} account-wide). Requested {count} would exceed the cap. "
                    f"Maximum additional orders now: {room}."
                ),
                data={"per_market_cap": STANDARD_RESTING_PER_MARKET,
                      "account_cap": STANDARD_RESTING_ACCOUNT,
                      "market_resting": market_resting,
                      "account_resting": account_resting,
                      "room": room},
            )
        account_id = _perp_account_id(creds)
        native = str(market["symbol"])
        is_buy = side == "buy"
        accepted = 0
        rejected = 0
        uncertain = 0
        not_attempted = 0
        submitted_sz = Decimal("0")
        child_ids: List[str] = []
        stop_reason: Optional[str] = None
        for index, (price, size) in enumerate(zip(prices, sizes)):
            if size <= 0:
                not_attempted += 1
                continue
            if _order_resting(creds, native=native, is_buy=is_buy, qty=size, price=price):
                accepted += 1
                submitted_sz += size
                continue
            status, oid = _submit_limit_resilient(
                creds, symbol=native, market_id=int(market["marketId"]),
                account_id=account_id, is_buy=is_buy, qty=size, limit_px=price,
            )
            if status == "accepted":
                accepted += 1
                submitted_sz += size
                if oid:
                    child_ids.append(oid)
            elif status == "rate_limited_exhausted":
                stop_reason = "RATE_LIMITED_ERROR"
                not_attempted += (len(prices) - index)
                break
            elif status == "ambiguous":
                uncertain += 1
                not_attempted += (len(prices) - index - 1)
                stop_reason = "AMBIGUOUS_SUBMISSION"
                break
            else:
                rejected += 1
            try:
                _emit_progress_entry(request,
                    status="submitting", placed=accepted+uncertain+rejected, total=count,
                    symbol=_display_symbol(native),
                    submission_mode="sequential",
                    current_child=index+1,
                    accepted=accepted,
                    rejected=rejected,
                    uncertain=uncertain,
                    unsubmitted=count-(accepted+uncertain+rejected),
                    elapsed_seconds=max(0.0, time.monotonic()-t0),
                )
            except Exception:
                pass
            remaining_after = count - (index + 1)
            if remaining_after > 0 and status == "accepted":
                time.sleep(LADDER_CHILD_PAUSE_SECONDS)
        remaining = count - accepted - rejected - uncertain - not_attempted
        if remaining < 0:
            remaining = 0
        partial = accepted not in (0, count)
        verified = accepted == count and rejected == 0 and uncertain == 0
        if verified:
            status_s = "success"
        elif accepted == 0:
            status_s = "failed"
        else:
            status_s = "partial"
        result = CanonicalLadderResult(
            symbol=_display_symbol(native), side=side,
            distribution=distribution, requested_order_count=count,
            submitted_order_count=accepted,
            requested_volume=format(total, "f"),
            submitted_volume=format(submitted_sz, "f"),
            batch_count=1,
            verified=verified,
            partial=partial,
            status=status_s,
            accepted_child_count=accepted,
            rejected_child_count=rejected,
            uncertain_child_count=uncertain,
            not_attempted_child_count=not_attempted,
            child_order_ids=child_ids or None,
            rate_limited=stop_reason == "RATE_LIMITED_ERROR",
            exchange_reason=stop_reason,
        )
        data = {
            "requested": count,
            "placed": accepted,
            "failed": rejected,
            "uncertain": uncertain,
            "remaining": not_attempted,
        }
        _emit_progress_entry(request, status="complete", placed=accepted, total=count, symbol=_display_symbol(native), submission_mode="sequential", accepted=accepted, rejected=rejected, uncertain=uncertain, elapsed_seconds=max(0.0, time.monotonic()-t0), milestone=True)
        if status_s == "failed":
            return make_failure(
                operation="ladder", exchange=name, account=creds["account"],
                code=stop_reason or "LADDER_FAILED",
                message=_redact(f"Placed 0/{count} children.", creds),
                ladder=result, data=data,
            )
        return make_success(
            operation="ladder", exchange=name, account=creds["account"],
            ladder=result, data=data,
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="ladder", exchange=name, account=creds["account"],
            code="LADDER_FAILED", message=_redact(str(exc), creds),
        )


def _cancel_one_resilient(creds: Mapping[str, str], *, symbol: str, market_id: int,
                          account_id: int, order_id: str) -> str:
    rate_tries = 0
    while True:
        try:
            _cancel_one(
                creds, symbol=symbol, market_id=market_id,
                account_id=account_id, order_id=order_id,
            )
            return "cancelled"
        except ReyaApiError as err:
            if err.is_rate_limited:
                rate_tries += 1
                if rate_tries > RATE_LIMIT_MAX_RETRIES:
                    return "rate_limited"
                _sleep_rate_limit(err)
                continue
            if err.ambiguous:
                still = any(_order_id(r) == str(order_id) for r in _open_order_rows(creds))
                return "still_open" if still else "cancelled"
            return "failed"


def _cancel_order_group(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    creds, err = _need_creds(account, "cancel_order_group")
    if err:
        return err
    assert creds is not None
    side = str(request.get("side") or "").lower()
    market = _resolve_market(str(request.get("symbol") or ""))
    if not market or side not in {"buy", "sell"}:
        return make_failure(
            operation="cancel_order_group", exchange=name, account=creds["account"],
            code="INVALID_REQUEST", message="Symbol and buy/sell side are required.",
        )
    try:
        native = str(market["symbol"])
        orders = _open_order_rows(creds)
        want_buy = side == "buy"
        targets = []
        for row in orders:
            if _order_symbol(row) != native:
                continue
            if _order_is_buy(row) != want_buy:
                continue
            oid = _order_id(row)
            if oid:
                targets.append(oid)
        account_id = _perp_account_id(creds)
        cancelled = 0
        failed = 0
        for index, oid in enumerate(targets):
            status = _cancel_one_resilient(
                creds, symbol=native, market_id=int(market["marketId"]),
                account_id=account_id, order_id=oid,
            )
            if status == "cancelled":
                cancelled += 1
            else:
                failed += 1
                if status == "rate_limited":
                    break
            if index + 1 < len(targets) and status == "cancelled":
                time.sleep(LADDER_CHILD_PAUSE_SECONDS)
        remaining = _open_order_rows(creds)
        still = [
            r for r in remaining
            if _order_symbol(r) == native and _order_id(r) in set(targets)
        ]
        result = CanonicalCancelGroupResult(
            symbol=_display_symbol(native), side=side,
            targeted_order_count=len(targets), cancelled_order_count=cancelled,
            confirmed_absent_count=len(targets) - len(still),
            remaining_target_count=len(still),
            verified=len(still) == 0,
            partial=bool(still) and cancelled > 0,
            requested_cancel_count=len(targets),
            verified_cancel_count=len(targets) - len(still),
            rate_limited=failed > 0 and cancelled < len(targets) and len(still) > 0,
        )
        return make_success(
            operation="cancel_order_group", exchange=name, account=creds["account"],
            cancel_group=result,
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="cancel_order_group", exchange=name, account=creds["account"],
            code="CANCEL_FAILED", message=_redact(str(exc), creds),
        )


def _close_position(account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    creds, err = _need_creds(account, "close_position")
    if err:
        return err
    assert creds is not None
    market = _resolve_market(str(request.get("symbol") or ""))
    if not market:
        return make_failure(
            operation="close_position", exchange=name, account=creds["account"],
            code="UNKNOWN_INSTRUMENT", message="Unknown Reya market.",
        )
    try:
        native = str(market["symbol"])
        positions = _wallet_book_rows(creds, "positions")
        pos = next((p for p in positions if str(p.get("symbol") or "") == native), None)
        qty = Decimal(str((pos or {}).get("qty") or (pos or {}).get("size") or "0"))
        if qty == 0:
            return make_failure(
                operation="close_position", exchange=name, account=creds["account"],
                code="NO_POSITION", message="No open position on this market.",
            )
        requested = request.get("volume") or request.get("size")
        close_qty = abs(Decimal(str(requested))) if requested else abs(qty)
        step = Decimal(str(market.get("qtyStepSize") or "0.001"))
        close_qty = _quantize(min(close_qty, abs(qty)), step)
        mark = Decimal(str(market.get("markPrice") or (pos or {}).get("markPrice") or "0"))
        tick = Decimal(str(market.get("tickSize") or "0.001"))
        is_long = _position_is_long(pos or {})
        # Close a long by selling (is_buy=False) below mark; close a short by buying above mark.
        is_buy = not is_long
        limit_px = _quantize(mark * (Decimal("1.01") if is_buy else Decimal("0.99")), tick, ROUND_HALF_UP)
        account_id = _perp_account_id(creds)
        raw = _create_limit(
            creds, symbol=native, market_id=int(market["marketId"]), account_id=account_id,
            is_buy=is_buy, qty=close_qty, limit_px=limit_px, tif="IOC", reduce_only=True,
        )
        order_id = str((raw or {}).get("orderId") or "") or None
        return make_success(
            operation="close_position", exchange=name, account=creds["account"],
            position_action=CanonicalPositionActionResult(
                operation="close_position",
                symbol=_display_symbol(native),
                verified=bool(order_id),
                current_side="long" if is_long else "short",
                current_size=format(abs(qty), "f"),
                exchange_order_id=order_id,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="close_position", exchange=name, account=creds["account"],
            code="CLOSE_FAILED", message=_redact(str(exc), creds),
        )


def _set_trigger(account: str, request: Mapping[str, Any], *, kind: str) -> CanonicalResponse:
    operation = f"set_{kind}"
    creds, err = _need_creds(account, operation)
    if err:
        return err
    assert creds is not None
    market = _resolve_market(str(request.get("symbol") or ""))
    price_raw = str(request.get("price") or "")
    if not market:
        return make_failure(
            operation=operation, exchange=name, account=creds["account"],
            code="UNKNOWN_INSTRUMENT", message="Unknown Reya market.",
        )
    if price_raw in {"", "0", "0.0"}:
        # Removal: cancel existing TP/SL of this kind on the market.
        try:
            native = str(market["symbol"])
            orders = _open_order_rows(creds)
            account_id = _perp_account_id(creds)
            removed = 0
            for row in orders:
                if str(row.get("symbol") or "") != native:
                    continue
                cls, _ = _order_classification(row)
                if (kind == "tp" and cls != "take_profit") or (kind == "sl" and cls != "stop_loss"):
                    continue
                oid = str(row.get("orderId") or row.get("id") or "")
                if oid:
                    _cancel_one(
                        creds, symbol=native, market_id=int(market["marketId"]),
                        account_id=account_id, order_id=oid,
                    )
                    removed += 1
            return make_success(
                operation=operation, exchange=name, account=creds["account"],
                position_action=CanonicalPositionActionResult(
                    operation=operation, symbol=_display_symbol(native),
                    verified=True, removed=True, message=f"removed {removed}",
                ),
            )
        except Exception as exc:  # noqa: BLE001
            return make_failure(
                operation=operation, exchange=name, account=creds["account"],
                code="PROTECTION_REMOVE_FAILED", message=_redact(str(exc), creds),
            )
    try:
        native = str(market["symbol"])
        positions = _wallet_book_rows(creds, "positions")
        pos = next((p for p in positions if str(p.get("symbol") or "") == native), None)
        qty = Decimal(str((pos or {}).get("qty") or (pos or {}).get("size") or "0"))
        if qty == 0:
            return make_failure(
                operation=operation, exchange=name, account=creds["account"],
                code="NO_POSITION", message="No open position to protect.",
            )
        tick = Decimal(str(market.get("tickSize") or "0.001"))
        trigger_px = _quantize(Decimal(price_raw), tick, ROUND_HALF_UP)
        # Protecting a LONG means selling to close (is_buy=False); SHORT buys back.
        is_buy = not _position_is_long(pos or {})
        # Child limit: slightly worse than trigger so it can fill inside the venue band.
        if is_buy:
            limit_px = _quantize(trigger_px * Decimal("1.005"), tick, ROUND_HALF_UP)
        else:
            limit_px = _quantize(trigger_px * Decimal("0.995"), tick, ROUND_HALF_UP)
        account_id = _perp_account_id(creds)
        # Replace existing same-kind trigger first.
        orders = _open_order_rows(creds)
        for row in orders:
            if str(row.get("symbol") or "") != native:
                continue
            cls, _ = _order_classification(row)
            if (kind == "tp" and cls != "take_profit") or (kind == "sl" and cls != "stop_loss"):
                continue
            oid = str(row.get("orderId") or row.get("id") or "")
            if oid:
                _cancel_one(
                    creds, symbol=native, market_id=int(market["marketId"]),
                    account_id=account_id, order_id=oid,
                )
        raw = _create_trigger(
            creds, symbol=native, market_id=int(market["marketId"]), account_id=account_id,
            is_buy=is_buy, trigger_px=trigger_px, limit_px=limit_px, kind=kind,
        )
        order_id = str((raw or {}).get("orderId") or "") or None
        return make_success(
            operation=operation, exchange=name, account=creds["account"],
            position_action=CanonicalPositionActionResult(
                operation=operation, symbol=_display_symbol(native),
                verified=bool(order_id), price=_wire_price(trigger_px),
                exchange_order_id=order_id,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation=operation, exchange=name, account=creds["account"],
            code="PROTECTION_FAILED", message=_redact(str(exc), creds),
        )


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def execute(request: Dict[str, Any]) -> CanonicalResponse:
    if not isinstance(request, dict):
        return make_failure(operation="", exchange=name, account="", code="INVALID_REQUEST",
                            message="Request must be a dict.")
    operation = str(request.get("operation") or "").strip()
    account = str(request.get("account") or "").strip()
    if not operation:
        return make_failure(operation="", exchange=name, account=account, code="INVALID_REQUEST",
                            message="Missing 'operation'.")
    if not account:
        return make_failure(operation=operation, exchange=name, account="", code="MISSING_ACCOUNT",
                            message="Missing 'account'.")
    try:
        if operation == "balance":
            return _balance(account)
        if operation in {"positions_orders", "positions_management"}:
            return _positions_orders(account, operation)
        if operation == "new_order":
            return _new_order(account, request)
        if operation == "ladder":
            return _ladder(account, request)
        if operation in {"cancel_order_group", "cancel_orders"}:
            return _cancel_order_group(account, request)
        if operation == "set_tp":
            return _set_trigger(account, request, kind="tp")
        if operation == "set_sl":
            return _set_trigger(account, request, kind="sl")
        if operation == "close_position":
            return _close_position(account, request)
        if operation == "resolve_instrument":
            return _resolve_instrument(account, request)
        if operation == "list_instruments":
            return _list_instruments(account)
        if operation == "market_price":
            return _market_price(account, request)
        if operation == "get_tickers":
            return _get_tickers(account, request)
    except Exception as exc:  # noqa: BLE001
        creds = _credentials(account)
        return make_failure(
            operation=operation, exchange=name, account=account,
            code="REYA_ERROR", message=_redact(str(exc), creds),
        )
    return make_failure(
        operation=operation, exchange=name, account=account,
        code="NOT_IMPLEMENTED", message=f"Reya does not implement '{operation}'.",
    )
