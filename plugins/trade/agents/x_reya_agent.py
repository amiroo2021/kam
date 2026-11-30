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
LADDER_ABSOLUTE_MAX_ORDERS = 50
LADDER_CHILD_PAUSE_SECONDS = 0.05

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
        body = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"Reya GET {path} HTTP {exc.code}: {body}") from exc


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
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"Reya POST {path} HTTP {exc.code}: {body}") from exc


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


def _perp_account_id(creds: Mapping[str, str]) -> int:
    rows = _get(f"/wallet/{creds['owner']}/accounts") or []
    for row in rows:
        if str(row.get("type") or "").upper() == "MAINPERP":
            return int(row["accountId"])
    if rows:
        return int(rows[0]["accountId"])
    raise RuntimeError("Reya returned no margin accounts for this wallet.")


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
        rows = _get(f"/wallet/{creds['owner']}/accountBalances") or []
        perp_id = _perp_account_id(creds)
        chosen = next((r for r in rows if int(r.get("accountId") or 0) == perp_id), None)
        if chosen is None and rows:
            chosen = rows[0]
        # OpenAPI AccountBalance: realBalance is the current published
        # collateral/equity. balanceDEPRECATED tracks net deposits and can
        # diverge (observed on metamask: 20000.92 vs 28324.20 with no positions).
        # The v2 wallet API does not publish available margin, IM, or MM.
        amount = (chosen or {}).get("realBalance") or "0"
        unit = str((chosen or {}).get("asset") or "RUSD")
        summary = CanonicalPortfolioSummary(
            account_value=_money(amount),
            withdrawable=_money(amount),
            margin_used="0.00",
            total_position_value="0.00",
            unit=unit,
        )
        return make_success(
            operation="balance", exchange=name, account=creds["account"],
            balance=normalize_balance(summary.account_value, unit),
            portfolio_summary=summary,
            data={
                "account_id": perp_id,
                "owner": creds["owner"],
                "signer": creds["signer"],
                "real_balance": str((chosen or {}).get("realBalance") or ""),
                "balance_deprecated": str((chosen or {}).get("balanceDEPRECATED") or ""),
                "margin_fields": "unpublished",
            },
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="balance", exchange=name, account=creds["account"],
            code="BALANCE_UNAVAILABLE", message=_redact(str(exc), creds),
        )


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
        raw_positions = _get(f"/wallet/{creds['owner']}/positions") or []
        raw_orders = _get(f"/wallet/{creds['owner']}/openOrders") or []
        markets = _markets()
        positions: List[CanonicalPosition] = []
        for row in raw_positions:
            qty = Decimal(str(row.get("qty") or row.get("quantity") or row.get("size") or "0"))
            if qty == 0:
                continue
            native = str(row.get("symbol") or "")
            display = _display_symbol(native)
            side = "long" if qty > 0 else "short"
            tp = sl = None
            for order in raw_orders:
                if str(order.get("symbol") or "") != native:
                    continue
                cls, _ = _order_classification(order)
                px = str(order.get("triggerPx") or order.get("triggerPrice") or "")
                if cls == "take_profit" and px:
                    tp = px
                elif cls == "stop_loss" and px:
                    sl = px
            positions.append(CanonicalPosition(
                symbol=display,
                side=side,
                size=format(abs(qty), "f"),
                entry_price=str(row.get("avgEntryPrice") or row.get("entryPrice") or "0"),
                pnl=str(row.get("unrealizedPnl") or row.get("pnl") or "0"),
                tp=tp, sl=sl,
                exchange_instrument=native,
                mark=str(row.get("markPrice") or "") or None,
            ))
        groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for row in raw_orders:
            native = str(row.get("symbol") or "")
            display = _display_symbol(native)
            is_buy = bool(row.get("isBuy") if "isBuy" in row else str(row.get("side") or "").lower() in {"buy", "long"})
            side = "buy" if is_buy else "sell"
            cls, _ = _order_classification(row)
            groups.setdefault((display, side, cls), []).append(row)
        order_groups: List[CanonicalOrderGroup] = []
        for (symbol, side, cls), rows in groups.items():
            sizes = [abs(Decimal(str(x.get("qty") or x.get("quantity") or x.get("remainingQty") or "0"))) for x in rows]
            prices = [Decimal(str(x.get("limitPx") or x.get("price") or x.get("triggerPx") or "0")) for x in rows]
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
                order_ids=[str(x.get("orderId") or x.get("id") or "") for x in rows],
                exchange_instrument=str(rows[0].get("symbol") or ""),
            ))
        return make_success(
            operation=operation, exchange=name, account=creds["account"],
            positions=positions, order_groups=order_groups,
            open_order_count=len(raw_orders),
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
    if count > LADDER_ABSOLUTE_MAX_ORDERS:
        return make_failure(
            operation="ladder", exchange=name, account=creds["account"],
            code="LADDER_TOO_LARGE",
            message=f"Ladder capped at {LADDER_ABSOLUTE_MAX_ORDERS} children.",
        )
    try:
        tick = Decimal(str(market.get("tickSize") or "0.001"))
        step = Decimal(str(market.get("qtyStepSize") or "0.001"))
        distribution = str(request.get("distribution") or "uniform")
        prices = build_ladder_prices_linear(start, end, count, tick)
        sizes, submitted_volume = allocate_ladder_sizes(total, count, step, distribution)
        account_id = _perp_account_id(creds)
        submitted = 0
        submitted_sz = Decimal("0")
        for price, size in zip(prices, sizes):
            if size <= 0:
                continue
            raw = _create_limit(
                creds, symbol=str(market["symbol"]), market_id=int(market["marketId"]),
                account_id=account_id, is_buy=(side == "buy"), qty=size, limit_px=price, tif="GTC",
            )
            submitted += 1
            submitted_sz += size
            time.sleep(LADDER_CHILD_PAUSE_SECONDS)
        result = CanonicalLadderResult(
            symbol=_display_symbol(str(market["symbol"])), side=side,
            distribution=distribution, requested_order_count=count,
            submitted_order_count=submitted,
            requested_volume=format(total, "f"),
            submitted_volume=format(submitted_sz, "f"),
            batch_count=1,
            verified=submitted == count,
            partial=submitted != count,
        )
        return make_success(operation="ladder", exchange=name, account=creds["account"], ladder=result)
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="ladder", exchange=name, account=creds["account"],
            code="LADDER_FAILED", message=_redact(str(exc), creds),
        )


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
        orders = _get(f"/wallet/{creds['owner']}/openOrders") or []
        targets = []
        for row in orders:
            if str(row.get("symbol") or "") != native:
                continue
            is_buy = bool(row.get("isBuy") if "isBuy" in row else str(row.get("side") or "").lower() in {"buy", "long"})
            if (is_buy and side != "buy") or (not is_buy and side != "sell"):
                continue
            oid = str(row.get("orderId") or row.get("id") or "")
            if oid:
                targets.append(oid)
        account_id = _perp_account_id(creds)
        cancelled = 0
        for oid in targets:
            _cancel_one(
                creds, symbol=native, market_id=int(market["marketId"]),
                account_id=account_id, order_id=oid,
            )
            cancelled += 1
        remaining = _get(f"/wallet/{creds['owner']}/openOrders") or []
        still = [
            r for r in remaining
            if str(r.get("symbol") or "") == native
            and str(r.get("orderId") or r.get("id") or "") in set(targets)
        ]
        result = CanonicalCancelGroupResult(
            symbol=_display_symbol(native), side=side,
            targeted_order_count=len(targets), cancelled_order_count=cancelled,
            confirmed_absent_count=len(targets) - len(still),
            remaining_target_count=len(still),
            verified=len(still) == 0,
            partial=bool(still) and cancelled > 0,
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
        positions = _get(f"/wallet/{creds['owner']}/positions") or []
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
        is_long = qty > 0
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
            orders = _get(f"/wallet/{creds['owner']}/openOrders") or []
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
        positions = _get(f"/wallet/{creds['owner']}/positions") or []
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
        is_buy = qty < 0
        # Child limit: slightly worse than trigger so it can fill inside the venue band.
        if is_buy:
            limit_px = _quantize(trigger_px * Decimal("1.005"), tick, ROUND_HALF_UP)
        else:
            limit_px = _quantize(trigger_px * Decimal("0.995"), tick, ROUND_HALF_UP)
        account_id = _perp_account_id(creds)
        # Replace existing same-kind trigger first.
        orders = _get(f"/wallet/{creds['owner']}/openOrders") or []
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
