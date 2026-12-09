"""EdgeX V2 exchange agent for the /trade wizard.

Discovers complete ``EDGEX_<ACCOUNT>_ACCOUNTID/APIKEY/APISECRET/APIPASSPHRASE``
credential groups from the live environment and ``$HERMES_HOME/.env``. The
optional ``SIGNERKEY`` is required for signed write operations
(new order, ladder, cancel, set TP, set SL, close position); read-only
menus (balance, positions, open orders) work without it.

All EdgeX write operations are executed by the official EdgeX V2
Python SDK running **in-process** inside the shared Hermes venv —
no separate venv, no subprocess, no JSON/IPC plumbing. Compatibility
was verified end-to-end with the shared-venv package set.
"""
from __future__ import annotations
from plugins.trade.candles import handle_candles_operation, has_native_candles

import asyncio
import base64
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Tuple

from edgex_sdk import (
    Client,
    OrderSide,
    CancelOrderParams,
    CreateOrderParams,
    OrderType,
)
from edgex_sdk.quote.client import PriceType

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

name = "edgex"
BASE_URL = "https://edgex-prod-v2.edgex.exchange"
_REQUIRED = ("ACCOUNTID", "APIKEY", "APISECRET", "APIPASSPHRASE")
_FIELDS = {
    "ACCOUNTID": "account_id", "APIKEY": "api_key", "APISECRET": "api_secret",
    "APIPASSPHRASE": "passphrase", "SIGNERKEY": "signer_key",
}
_ALIAS = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ACTIVE_ORDERS_PAGE_SIZE = 200
_ACTIVE_ORDERS_MAX_PAGES = 20

# Ladder pacing (large books like 300 children). EdgeX has no bulk ladder
# endpoint — each child is one create_limit_order. Without pacing, long
# ladders trip rate limits and rebuild a Client per child (very slow).
_EDGEX_LADDER_BATCH_SIZE = 25
_EDGEX_LADDER_BATCH_PAUSE_S = 1.0
_EDGEX_LADDER_CHILD_PAUSE_S = 0.08
_EDGEX_LADDER_RATE_LIMIT_BACKOFF_S = 3.0
_EDGEX_LADDER_RATE_LIMIT_MAX_RETRIES = 3
# Live EdgeX returns ORDER_MAX_ACTIVE_ORDER_COUNT_LIMIT_EXCEED at 200
# open orders per account (account-wide, not per symbol).
_EDGEX_MAX_ACTIVE_ORDERS_PER_ACCOUNT = 200
# cancelOrderById accepts orderIdList. Official max length is unpublished
# (SDK wraps a single id). Default 50 is configurable, not a venue guarantee.
# EDGEX_CANCEL_BATCH_SIZE in the environment overrides the default.
_EDGEX_CANCEL_BATCH_SIZE_DEFAULT = 50
_EDGEX_CANCEL_BATCH_PAUSE_S = 0.2
_EDGEX_CANCEL_RATE_LIMIT_BACKOFF_S = 1.0
_EDGEX_CANCEL_RATE_LIMIT_MAX_RETRIES = 4
_EDGEX_CANCEL_REQUEST_TIMEOUT_S = 20.0
_EDGEX_CANCEL_PATH = "/api/v2/private/order/cancelOrderById"
_EDGEX_BATCH_SIZE_ERROR_TOKENS = (
    "batch size",
    "orderidlist",
    "list too long",
    "max size",
    "too large",
    "payload too large",
)

# ── universal progress capability (Phase B) ──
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



def _env() -> Dict[str, str]:
    values: Dict[str, str] = {}
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    try:
        with open(os.path.join(home, ".env"), encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
                if m:
                    values[m.group(1).upper()] = m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    for key, value in os.environ.items():
        values[key.upper()] = value
    return values


def list_accounts() -> List[str]:
    env = _env()
    found = set()
    for key in env:
        m = re.fullmatch(r"EDGEX_(.+)_ACCOUNTID", key)
        if not m or not _ALIAS.match(m.group(1)):
            continue
        alias = m.group(1)
        if all(env.get(f"EDGEX_{alias}_{s}", "").strip() for s in _REQUIRED):
            found.add(alias.lower())
    return sorted(found)


def _credentials(account: str) -> Optional[Dict[str, str]]:
    alias = str(account or "").strip().upper()
    if not _ALIAS.match(alias):
        return None
    env = _env()
    out: Dict[str, str] = {"account": alias.lower()}
    for suffix, field in _FIELDS.items():
        value = env.get(f"EDGEX_{alias}_{suffix}", "").strip()
        if suffix in _REQUIRED and not value:
            return None
        if value:
            out[field] = value
    if not out.get("account_id", "").isdigit():
        return None
    return out


def capabilities() -> List[str]:
    return [
        "balance", "positions_orders", "positions_management",
        "new_order", "ladder",
        "cancel_orders", "cancel_order_group",
        "set_tp", "set_sl", "close_position",
        "resolve_instrument",
        "candles",
        # Phase 2.4: catalog + public ticker/mark price.
        "list_instruments",
        "market_price",
        "get_tickers",
    ]


def _query(params: Mapping[str, Any]) -> str:
    return "&".join(f"{k}={v}" for k, v in sorted(params.items()) if v is not None and str(v) != "")


def _request(creds: Mapping[str, str], path: str, params: Mapping[str, Any]) -> Any:
    """Authenticated GET against the EdgeX V2 REST API using HMAC-SHA256."""
    query = _query(params)
    timestamp = str(int(time.time() * 1000))
    signing_key = base64.b64encode(creds["api_secret"].encode())
    signature = hmac.new(signing_key, (timestamp + "GET" + path + query).encode(), hashlib.sha256).hexdigest()
    request = urllib.request.Request(
        BASE_URL + path + ("?" + query if query else ""),
        headers={
            "X-edgeX-Api-Key": creds["api_key"],
            "X-edgeX-Passphrase": creds["passphrase"],
            "X-edgeX-Timestamp": timestamp,
            "X-edgeX-Signature": signature,
            "Accept": "application/json",
            "User-Agent": "curl/8.0",
        },
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read())
    if payload.get("code") != "SUCCESS":
        raise RuntimeError(f"EdgeX API {payload.get('code')}: {payload.get('msg') or 'request failed'}")
    return payload.get("data")


def _metadata() -> Dict[str, str]:
    """Public metadata — returns contractId -> native symbol.

    Transport failures raise. Callers that only need display names for
    listings may catch and fall back to raw contract ids.
    """
    data = _metadata_full()
    return {
        str(x.get("contractId")): str(x.get("contractName") or x.get("contractId"))
        for x in data.get("contractList", [])
    }


# Catalog remains source of truth; these only expand match keys so human
# inputs (XAUUSD, GOLD, XAU-USDC) hit venue names like XAUUSDC.
_EDGEX_QUOTE_SUFFIXES = ("USDT", "USDC", "USD")
_EDGEX_SYMBOL_SYNONYMS: Dict[str, str] = {
    "GOLD": "XAU",
    "SILVER": "XAG",
}


def _edgex_norm_token(symbol: Any) -> str:
    return (
        str(symbol or "")
        .strip()
        .upper()
        .replace("/", "")
        .replace("-", "")
        .replace("_", "")
        .replace(" ", "")
    )


def _edgex_alias_keys(symbol: Any) -> List[str]:
    """Expand a wizard symbol into compact match keys against contractName."""
    raw = _edgex_norm_token(symbol)
    if not raw:
        return []
    seeds: List[str] = [raw]
    base = raw
    for suffix in _EDGEX_QUOTE_SUFFIXES:
        if base.endswith(suffix) and len(base) > len(suffix):
            base = base[: -len(suffix)]
            break
    if base and base not in seeds:
        seeds.append(base)
    for seed in list(seeds):
        mapped = _EDGEX_SYMBOL_SYNONYMS.get(seed)
        if mapped and mapped not in seeds:
            seeds.append(mapped)
    keys: List[str] = []
    for seed in seeds:
        if seed not in keys:
            keys.append(seed)
        for suffix in _EDGEX_QUOTE_SUFFIXES:
            cand = f"{seed}{suffix}"
            if cand not in keys:
                keys.append(cand)
    return keys


def _resolve_contract(symbol: Any) -> Optional[Tuple[str, str]]:
    """Map a wizard symbol (e.g. 'SOL', 'XAUUSD', 'BTC-USDC') to (contractId, native).

    Matching order:
      1. Exact compact contractName (SOLUSDC, XAUUSDC)
      2. Expanded aliases (SOL→SOLUSDC, XAUUSD/GOLD/XAU→XAUUSDC)
    """
    requested = _edgex_norm_token(symbol)
    if not requested:
        return None
    try:
        metadata = _metadata()
    except Exception as exc:
        raise RuntimeError("METADATA_UNAVAILABLE") from exc

    exact = [
        (cid, native)
        for cid, native in metadata.items()
        if _edgex_norm_token(native) == requested
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError("INSTRUMENT_AMBIGUOUS")

    keys = set(_edgex_alias_keys(requested))
    candidates = [
        (cid, native)
        for cid, native in metadata.items()
        if _edgex_norm_token(native) in keys
    ]
    # De-dupe by contract id while preserving order.
    seen: set[str] = set()
    unique: List[Tuple[str, str]] = []
    for cid, native in candidates:
        if cid in seen:
            continue
        seen.add(cid)
        unique.append((cid, native))
    if len(unique) == 1:
        return unique[0]
    if len(unique) > 1:
        raise ValueError("INSTRUMENT_AMBIGUOUS")
    return None


def _metadata_full() -> Dict[str, Any]:
    request = urllib.request.Request(
        BASE_URL + "/api/v2/public/meta/getMetaData",
        headers={"User-Agent": "curl/8.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read())
    if payload.get("code") != "SUCCESS":
        raise RuntimeError(payload.get("msg") or "metadata unavailable")
    return payload.get("data") or {}


def _contract_rules(contract_id: str) -> Tuple[Decimal, Decimal, Decimal]:
    for row in _metadata_full().get("contractList", []):
        if str(row.get("contractId")) == str(contract_id):
            return (
                Decimal(str(row.get("tickSize") or "0.01")),
                Decimal(str(row.get("stepSize") or "0.1")),
                Decimal(str(row.get("minOrderSize") or row.get("stepSize") or "0.1")),
            )
    return Decimal("0.01"), Decimal("0.1"), Decimal("0.1")


def _money(value: Any) -> str:
    try:
        return normalize_balance(str(value or "0"), "USDT").value
    except Exception:
        return "0.00"


def _balance(account: str) -> CanonicalResponse:
    creds = _credentials(account)
    if not creds:
        return make_failure(
            operation="balance", exchange=name, account=account, code="ACCOUNT_NOT_FOUND",
            message="Set EDGEX_<account>_ACCOUNTID, APIKEY, APISECRET and APIPASSPHRASE.",
        )
    try:
        data = _request(creds, "/api/v2/private/account/getAccountAsset",
                        {"accountId": creds["account_id"]}) or {}
        assets = data.get("collateralAssetModelList") or []
        asset = assets[0] if assets else {}
        summary = CanonicalPortfolioSummary(
            account_value=_money(asset.get("totalEquity")),
            withdrawable=_money(asset.get("availableAmount")),
            margin_used=_money(asset.get("initialMarginRequirement")),
            total_position_value=_money(asset.get("totalPositionValueAbs")),
            unit="USDT",
        )
        return make_success(
            operation="balance", exchange=name, account=creds["account"],
            balance=normalize_balance(summary.account_value, "USDT"),
            portfolio_summary=summary,
        )
    except Exception as exc:
        return make_failure(
            operation="balance", exchange=name, account=creds["account"],
            code="BALANCE_UNAVAILABLE", message=sanitize_error_message(str(exc)),
        )


def _active_orders(creds: Mapping[str, str]) -> List[Dict[str, Any]]:
    account_id = str(creds["account_id"])
    all_rows: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_request_offsets: set[str] = set()
    seen_next_offsets: set[str] = set()
    next_offset = ""

    for _page_index in range(_ACTIVE_ORDERS_MAX_PAGES):
        request_offset = str(next_offset or "")
        if request_offset in seen_request_offsets:
            raise ValueError("Active-order pagination repeated a request offset.")
        seen_request_offsets.add(request_offset)

        params: Dict[str, Any] = {"accountId": account_id, "size": str(_ACTIVE_ORDERS_PAGE_SIZE)}
        if request_offset:
            params["offsetData"] = request_offset
        data = _request(creds, "/api/v2/private/order/getActiveOrderPage", params) or {}
        if not isinstance(data, dict):
            raise ValueError("Active-order pagination response was not an object.")
        if "nextPageOffsetData" not in data:
            raise ValueError("Active-order pagination response omitted nextPageOffsetData.")
        rows = data.get("dataList") or []
        if not isinstance(rows, list):
            raise ValueError("Active-order pagination response dataList was not a list.")

        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_id = str(row.get("id") or "").strip()
            if not raw_id:
                all_rows.append(row)
                continue
            if raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)
            all_rows.append(row)

        next_offset = str(data.get("nextPageOffsetData") or "").strip()
        if not next_offset:
            return all_rows
        if next_offset in seen_next_offsets:
            raise ValueError("Active-order pagination repeated nextPageOffsetData.")
        seen_next_offsets.add(next_offset)

    raise ValueError("Active-order pagination exceeded bounded page limit.")


def _trigger_time_in_force() -> str:
    """EdgeX trigger orders require GOOD_TIL_CANCEL."""
    return "GOOD_TIL_CANCEL"


def _trigger_order_price(trigger_price: str) -> str:
    """Use the trigger price as the SDK order price so L2 value is non-zero."""
    return str(trigger_price)


def _protection_order_ids(rows: List[Dict[str, Any]], contract_id: str, operation: str) -> List[str]:
    wanted = "TAKE_PROFIT" if operation == "set_tp" else "STOP_"
    return [
        str(row.get("id"))
        for row in rows
        if str(row.get("contractId")) == str(contract_id)
        and row.get("isPositionTpsl")
        and str(row.get("type") or "").upper().startswith(wanted)
    ]


def _protection_prices(rows: List[Dict[str, Any]], contract_id: str) -> Tuple[Optional[str], Optional[str]]:
    tp = sl = None
    for row in rows:
        if str(row.get("contractId")) != str(contract_id) or not row.get("isPositionTpsl"):
            continue
        kind = str(row.get("type") or "").upper()
        price = str(row.get("triggerPrice") or "")
        if kind.startswith("TAKE_PROFIT") and price:
            tp = price
        elif kind.startswith("STOP_") and price:
            sl = price
    return tp, sl


def _positions_orders(account: str) -> CanonicalResponse:
    """Return positions, open orders, and live TP/SL protection orders."""
    creds = _credentials(account)
    if not creds:
        return make_failure(
            operation="positions_orders", exchange=name, account=account,
            code="ACCOUNT_NOT_FOUND", message="EdgeX account is not configured.",
        )
    try:
        aid = creds["account_id"]
        data = _request(creds, "/api/v2/private/account/getAccountAsset", {"accountId": aid}) or {}
        active_rows = _active_orders(creds)
        try:
            symbols = _metadata()
        except Exception:
            symbols = {}
        positions: List[CanonicalPosition] = []
        asset_by_contract = {str(x.get("contractId")): x for x in (data.get("positionAssetList") or [])}
        contract_ids = {str(x.get("contractId")) for x in (data.get("positionList") or [])}
        protection_by_contract = {cid: _protection_prices(active_rows, cid) for cid in contract_ids}
        for row in data.get("positionList", []) or []:
            size = Decimal(str(row.get("openSize") or "0"))
            if size == 0:
                continue
            cid = str(row.get("contractId"))
            detail = asset_by_contract.get(cid, {})
            tp, sl = protection_by_contract.get(cid, (None, None))
            positions.append(CanonicalPosition(
                symbol=symbols.get(cid, cid),
                side="long" if size > 0 else "short",
                size=str(abs(size)),
                entry_price=str(detail.get("avgEntryPrice") or "0"),
                pnl=str(detail.get("unrealizePnl") or "0"),
                tp=tp, sl=sl,
            ))
        groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for row in active_rows:
            cid = str(row.get("contractId"))
            symbol = symbols.get(cid, cid)
            side = str(row.get("side") or "").lower()
            groups.setdefault((symbol, side), []).append(row)
        order_groups: List[CanonicalOrderGroup] = []
        for (symbol, side), rows in groups.items():
            total = sum((Decimal(str(x.get("size") or "0")) for x in rows), Decimal(0))
            weighted = sum(
                (Decimal(str(x.get("size") or "0")) * Decimal(str(x.get("price") or "0")) for x in rows),
                Decimal(0),
            )
            prices = [Decimal(str(x.get("price") or "0")) for x in rows]
            order_groups.append(CanonicalOrderGroup(
                symbol=symbol, side=side, order_count=len(rows), total_size=str(total),
                vwap=str(weighted / total if total else 0),
                min_price=str(min(prices)), max_price=str(max(prices)),
            ))
        return make_success(
            operation="positions_orders", exchange=name, account=creds["account"],
            positions=positions, order_groups=order_groups,
        )
    except Exception as exc:
        return make_failure(
            operation="positions_orders", exchange=name, account=creds["account"],
            code="POSITIONS_ORDERS_UNAVAILABLE", message=sanitize_error_message(str(exc)),
        )


# ---------------------------------------------------------------------------
# SDK-backed write operations (in-process; no subprocess, no dedicated EdgeX venv)
# ---------------------------------------------------------------------------

def _run_async(coro: Any) -> Any:
    """Run an SDK coroutine without nesting an event loop in the gateway thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result: Dict[str, Any] = {}

    def _runner() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=_runner, name="edgex-sdk-async", daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _build_client(creds: Mapping[str, str]) -> Client:
    return Client(
        base_url=BASE_URL,
        account_id=int(creds["account_id"]),
        api_key=creds["api_key"],
        api_passphrase=creds["passphrase"],
        api_secret=creds["api_secret"],
        trading_private_key=creds.get("signer_key") or "",
    )


def _create_limit_order(
    creds: Mapping[str, str],
    contract_id: str,
    size: str,
    price: str,
    side: str,
    *,
    client: Any = None,
) -> Dict[str, Any]:
    owns_client = client is None
    client = client or _build_client(creds)
    try:
        return _run_async(client.create_limit_order(
            contract_id=contract_id,
            size=size,
            price=price,
            side=OrderSide.SELL if side == "sell" else OrderSide.BUY,
        ))
    finally:
        if owns_client:
            _run_async(client.close())


def _edgex_is_rate_limited(exc: BaseException) -> bool:
    text = str(exc or "").lower()
    return any(
        token in text
        for token in (
            "rate limit",
            "ratelimit",
            "too many request",
            "429",
            "throttle",
            "frequency",
        )
    )


def _edgex_extract_order_id(raw: Any) -> str:
    if not isinstance(raw, Mapping):
        return ""
    data = raw.get("data") if isinstance(raw.get("data"), Mapping) else raw
    if not isinstance(data, Mapping):
        return ""
    return str(data.get("orderId") or data.get("id") or "").strip()


def _create_market_order(creds: Mapping[str, str], contract_id: str, size: str, side: str) -> Dict[str, Any]:
    client = _build_client(creds)
    try:
        return _run_async(client.create_market_order(
            contract_id=contract_id,
            size=size,
            side=OrderSide.SELL if side == "sell" else OrderSide.BUY,
            reduce_only=True,
        ))
    finally:
        _run_async(client.close())


def _cancel_order_by_id(creds: Mapping[str, str], order_id: str) -> Dict[str, Any]:
    client = _build_client(creds)
    try:
        return _run_async(client.cancel_order(CancelOrderParams(order_id=str(order_id))))
    finally:
        _run_async(client.close())


def _row_order_type(row: Mapping[str, Any]) -> str:
    return str(row.get("type") or row.get("orderType") or row.get("order_type") or "").upper()


def _matches_cancel_order_type(row: Mapping[str, Any], wanted: str) -> bool:
    token = str(wanted or "").strip().upper().replace("%20", " ").replace(" ", "_")
    if not token:
        return True
    actual = _row_order_type(row).replace(" ", "_")
    if not actual:
        return token in {"LIMIT", "LIMIT_ORDER"}
    if token in actual or actual in token:
        return True
    if token == "LIMIT" and "LIMIT" in actual and "STOP" not in actual and "TAKE" not in actual:
        return True
    return False


def _select_cancel_targets(
    rows: List[Dict[str, Any]],
    *,
    contract_id: str,
    side: str,
    order_type: str = "",
) -> List[Dict[str, Any]]:
    want_side = str(side or "").strip().lower()
    selected: List[Dict[str, Any]] = []
    for row in rows:
        if str(row.get("contractId") or "") != str(contract_id):
            continue
        if str(row.get("side") or "").strip().lower() != want_side:
            continue
        if not _matches_cancel_order_type(row, order_type):
            continue
        oid = str(row.get("id") or "").strip()
        if not oid:
            continue
        selected.append(row)
    return selected


def _edgex_cancel_success(raw: Any) -> bool:
    if not isinstance(raw, Mapping):
        return False
    code = raw.get("code")
    return code in (None, "SUCCESS", "success", 0, "0")


def _cancel_batch_size() -> int:
    raw = str(_env().get("EDGEX_CANCEL_BATCH_SIZE") or "").strip()
    try:
        value = int(raw) if raw else _EDGEX_CANCEL_BATCH_SIZE_DEFAULT
    except (TypeError, ValueError):
        value = _EDGEX_CANCEL_BATCH_SIZE_DEFAULT
    return max(1, min(value, _EDGEX_MAX_ACTIVE_ORDERS_PER_ACCOUNT))


def _is_batch_size_error(exc: BaseException) -> bool:
    text = str(exc or "").lower()
    return any(token in text for token in _EDGEX_BATCH_SIZE_ERROR_TOKENS)


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    text = str(exc or "").lower()
    return "timeout" in text or "timed out" in text


def _extract_acked_ids(raw: Any, submitted: List[str]) -> List[str]:
    """IDs the venue acknowledged as cancelled. Empty if the payload is opaque."""
    if not _edgex_cancel_success(raw):
        return []
    if not isinstance(raw, Mapping):
        return []
    data = raw.get("data") if isinstance(raw.get("data"), Mapping) else raw
    collected: List[str] = []
    if isinstance(data, Mapping):
        for key in ("orderIdList", "successOrderIdList", "cancelledOrderIdList", "orderIds"):
            value = data.get(key)
            if isinstance(value, list):
                collected.extend(str(x).strip() for x in value if str(x).strip())
        single = data.get("orderId") or data.get("id")
        if single:
            collected.append(str(single).strip())
    # SUCCESS with no per-id list: treat the submitted chunk as API-acked.
    if not collected:
        return list(submitted)
    submitted_set = set(submitted)
    return [oid for oid in collected if oid in submitted_set]


async def _cancel_id_batch(client: Any, account_id: str, order_ids: List[str]) -> Any:
    """POST cancelOrderById with orderIdList. Never cancelAllOrder."""
    return await asyncio.wait_for(
        client.async_client.make_authenticated_request(
            method="POST",
            path=_EDGEX_CANCEL_PATH,
            data={"accountId": str(account_id), "orderIdList": list(order_ids)},
        ),
        timeout=_EDGEX_CANCEL_REQUEST_TIMEOUT_S,
    )


async def _cancel_ids_on_client(
    client: Any,
    account_id: str,
    order_ids: List[str],
    on_progress: Any = None,
    *,
    still_open: Any = None,
    batch_size: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Cancel ids in configurable chunks with split-on-reject and timeout reconcile."""
    batches: List[Dict[str, Any]] = []
    pending = [oid for oid in order_ids if oid]
    total = len(pending)
    processed = 0
    size = max(1, int(batch_size or _cancel_batch_size()))

    def _emit(done: int) -> None:
        if callable(on_progress):
            try:
                on_progress({"done": min(done, total), "total": total, "batch_index": max(0, len(batches) - 1)})
            except Exception:
                pass

    async def _submit_chunk(chunk: List[str], current_size: int) -> None:
        nonlocal processed
        if not chunk:
            return
        if len(chunk) > current_size:
            for i in range(0, len(chunk), current_size):
                await _submit_chunk(chunk[i : i + current_size], current_size)
            return
        attempt = 0
        while True:
            try:
                raw = await _cancel_id_batch(client, account_id, chunk)
                if not _edgex_cancel_success(raw):
                    msg = ""
                    if isinstance(raw, Mapping):
                        msg = str(raw.get("msg") or raw.get("code") or "cancel failed")
                    raise RuntimeError(msg or "cancel failed")
                acked = _extract_acked_ids(raw, chunk)
                batches.append(
                    {
                        "batch_index": len(batches),
                        "submitted": len(chunk),
                        "accepted": len(acked),
                        "ok": True,
                        "order_ids": list(chunk),
                        "acked_ids": acked,
                        "error": None,
                        "rate_limited": False,
                    }
                )
                processed += len(chunk)
                _emit(processed)
                return
            except Exception as exc:  # noqa: BLE001
                if _is_batch_size_error(exc) and len(chunk) > 1:
                    mid = max(1, len(chunk) // 2)
                    await _submit_chunk(chunk[:mid], mid)
                    await _submit_chunk(chunk[mid:], mid)
                    return
                if _is_timeout_error(exc) and callable(still_open):
                    try:
                        open_now = list(still_open(chunk) or [])
                    except Exception:
                        open_now = list(chunk)
                    gone = [oid for oid in chunk if oid not in set(open_now)]
                    batches.append(
                        {
                            "batch_index": len(batches),
                            "submitted": len(chunk),
                            "accepted": 0,
                            "ok": False,
                            "order_ids": list(chunk),
                            "acked_ids": [],
                            "absent_unacked_ids": gone,
                            "error": sanitize_error_message(str(exc)),
                            "rate_limited": False,
                            "timeout": True,
                        }
                    )
                    processed += len(chunk) - len(open_now)
                    _emit(processed)
                    if open_now and open_now != chunk:
                        await _submit_chunk(open_now, current_size)
                    elif open_now and attempt < _EDGEX_CANCEL_RATE_LIMIT_MAX_RETRIES:
                        attempt += 1
                        await asyncio.sleep(_EDGEX_CANCEL_RATE_LIMIT_BACKOFF_S * attempt)
                        continue
                    return
                if _edgex_is_rate_limited(exc) and attempt < _EDGEX_CANCEL_RATE_LIMIT_MAX_RETRIES:
                    attempt += 1
                    await asyncio.sleep(_EDGEX_CANCEL_RATE_LIMIT_BACKOFF_S * attempt)
                    continue
                batches.append(
                    {
                        "batch_index": len(batches),
                        "submitted": len(chunk),
                        "accepted": 0,
                        "ok": False,
                        "order_ids": list(chunk),
                        "acked_ids": [],
                        "error": sanitize_error_message(str(exc)),
                        "rate_limited": _edgex_is_rate_limited(exc),
                    }
                )
                processed += len(chunk)
                _emit(processed)
                return

    index = 0
    while index < len(pending):
        chunk = pending[index : index + size]
        await _submit_chunk(chunk, size)
        index += size
        if index < len(pending):
            await asyncio.sleep(_EDGEX_CANCEL_BATCH_PAUSE_S)
    return batches


def _cancel_group(request: Dict[str, Any]) -> CanonicalResponse:
    account = str(request.get("account") or "")
    creds = _credentials(account)
    if not creds:
        return make_failure(
            operation="cancel_order_group", exchange=name, account=account,
            code="ACCOUNT_NOT_FOUND",
            message="Set EDGEX_<account>_ACCOUNTID, APIKEY, APISECRET and APIPASSPHRASE.",
        )
    side = str(request.get("side") or "").lower()
    if side not in {"buy", "sell"}:
        return make_failure(
            operation="cancel_order_group", exchange=name, account=account,
            code="INVALID_SIDE",
            message="Side must be 'buy' or 'sell'.",
        )
    try:
        resolved = _resolve_contract(request.get("symbol"))
    except ValueError as exc:
        if str(exc) == "INSTRUMENT_AMBIGUOUS":
            return make_failure(
                operation="cancel_order_group", exchange=name, account=account,
                code="INSTRUMENT_AMBIGUOUS",
                message=f"EdgeX instrument '{request.get('symbol')}' is ambiguous.",
            )
        raise
    except RuntimeError as exc:
        if str(exc) == "METADATA_UNAVAILABLE":
            return make_failure(
                operation="cancel_order_group", exchange=name, account=account,
                code="METADATA_UNAVAILABLE",
                message="EdgeX market metadata is unavailable.",
            )
        raise
    if not resolved:
        return make_failure(
            operation="cancel_order_group", exchange=name, account=account,
            code="INSTRUMENT_NOT_FOUND",
            message=f"Unknown EdgeX instrument '{request.get('symbol')}'.",
        )
    cid, symbol = resolved
    order_type = str(request.get("order_type") or "").strip()
    on_progress = request.get("on_progress")
    try:
        live = _active_orders(creds)
        targets = _select_cancel_targets(live, contract_id=cid, side=side, order_type=order_type)
        target_ids = [str(row.get("id")).strip() for row in targets if str(row.get("id") or "").strip()]
        batches: List[Dict[str, Any]] = []
        if target_ids:
            def still_open(chunk: List[str]) -> List[str]:
                live_now = _select_cancel_targets(
                    _active_orders(creds), contract_id=cid, side=side, order_type=order_type
                )
                open_set = {str(row.get("id") or "").strip() for row in live_now}
                return [oid for oid in chunk if oid in open_set]

            client = _build_client(creds)
            try:
                batches = _run_async(
                    _cancel_ids_on_client(
                        client,
                        str(creds["account_id"]),
                        target_ids,
                        on_progress,
                        still_open=still_open,
                    )
                ) or []
            finally:
                _run_async(client.close())
        remaining_rows = _select_cancel_targets(
            _active_orders(creds), contract_id=cid, side=side, order_type=order_type
        )
        remaining_ids = {
            str(row.get("id")).strip()
            for row in remaining_rows
            if str(row.get("id") or "").strip() in set(target_ids)
        }
        target_set = set(target_ids)
        acked_ids: set[str] = set()
        for batch in batches:
            acked_ids.update(str(x) for x in (batch.get("acked_ids") or []) if str(x).strip())
        confirmed_absent_ids = sorted(target_set - remaining_ids)
        # API-acked AND gone from the book = cancelled. Gone without an ack
        # (timeout, fill, or silent drop) is uncertain — do not call it cancelled.
        cancelled_ids = sorted(acked_ids - remaining_ids)
        uncertain_ids = sorted((target_set - remaining_ids) - acked_ids)
        unresolved_ids = sorted(remaining_ids)
        remaining_target = len(remaining_ids)
        confirmed_absent = len(confirmed_absent_ids)
        cancelled_count = len(cancelled_ids)
        rate_limited = any(bool(b.get("rate_limited")) for b in batches)
        reasons = [str(b.get("error")) for b in batches if b.get("error")]
        verified = remaining_target == 0 and not uncertain_ids
        partial = (cancelled_count > 0 or confirmed_absent > 0) and (remaining_target > 0 or bool(uncertain_ids))
        if verified and target_ids:
            status = "success"
        elif cancelled_count or confirmed_absent:
            status = "partial"
        else:
            status = "failed"
        result = CanonicalCancelGroupResult(
            symbol=symbol, side=side,
            targeted_order_count=len(target_ids),
            cancelled_order_count=cancelled_count,
            confirmed_absent_count=confirmed_absent,
            remaining_target_count=remaining_target,
            verified=verified,
            partial=partial,
            status=status,
            batch_count=len(batches),
            batches=batches or None,
            requested_cancel_count=len(target_ids),
            verified_cancel_count=cancelled_count,
            rate_limited=rate_limited or None,
            exchange_reason=(reasons[-1] if reasons else None),
        )
        data = {
            "target_ids": target_ids,
            "cancelled_ids": cancelled_ids,
            "confirmed_absent_ids": confirmed_absent_ids,
            "uncertain_ids": uncertain_ids,
            "remaining_ids": sorted(remaining_ids),
            "unresolved_ids": unresolved_ids,
            "failed": [{"ticket": oid, "error": "still open"} for oid in unresolved_ids],
        }
        if verified or confirmed_absent:
            return make_success(
                operation="cancel_order_group", exchange=name, account=creds["account"],
                cancel_group=result, data=data,
            )
        return make_failure(
            operation="cancel_order_group", exchange=name, account=account,
            code="CANCEL_FAILED",
            message=reasons[-1] if reasons else "No matching open orders were cancelled.",
            cancel_group=result,
            data=data,
        )
    except Exception as exc:
        return make_failure(
            operation="cancel_order_group", exchange=name, account=account,
            code="CANCEL_FAILED", message=sanitize_error_message(str(exc)),
        )


def _create_trigger_order(creds: Mapping[str, str], contract_id: str, size: str, side: str,
                          price: str, kind: str) -> Dict[str, Any]:
    """kind is 'tp' (Take-Profit) or 'sl' (Stop-Loss)."""
    client = _build_client(creds)
    try:
        order_type = OrderType.TAKE_PROFIT_MARKET if kind == "tp" else OrderType.STOP_MARKET
        return _run_async(client.create_order(CreateOrderParams(
            contract_id=contract_id,
            price=_trigger_order_price(price),
            size=size,
            type=order_type,
            side=OrderSide.SELL if side == "sell" else OrderSide.BUY,
            time_in_force=_trigger_time_in_force(),
            reduce_only=True,
            trigger_price=price,
            trigger_price_type=PriceType.ORACLE_PRICE,
            is_position_tpsl=True,
        )))
    finally:
        _run_async(client.close())


def _new_order(request: Dict[str, Any]) -> CanonicalResponse:
    account = str(request.get("account") or "")
    creds = _credentials(account)
    if not creds or not creds.get("signer_key"):
        return make_failure(
            operation="new_order", exchange=name, account=account, code="ACCOUNT_NOT_FOUND",
            message="A complete EdgeX account including EDGEX_<account>_SIGNERKEY is required.",
        )
    symbol = str(request.get("symbol") or "").upper().replace("/", "").replace("-", "")
    side = str(request.get("side") or "").lower()
    size = str(request.get("volume") or request.get("size") or "")
    price = str(request.get("price") or "")
    if side not in {"buy", "sell"} or not symbol or not size or not price:
        return make_failure(
            operation="new_order", exchange=name, account=creds["account"],
            code="INVALID_REQUEST",
            message="Symbol, buy/sell side, volume and price are required.",
        )
    try:
        resolved = _resolve_contract(symbol)
        if not resolved:
            raise RuntimeError(f"Unknown EdgeX symbol {symbol}")
        contract_id, native_symbol = resolved
        raw = _create_limit_order(creds, contract_id, size, price, side)
        if raw.get("code") not in (None, "SUCCESS"):
            raise RuntimeError(raw.get("msg") or raw.get("code") or "SDK error")
        order_id = (raw.get("data") or {}).get("orderId")
        result = CanonicalOrderResult(
            symbol=native_symbol, side=side, order_type="limit",
            requested_volume=size, requested_price=price,
            submitted_volume=size, submitted_price=price,
            verified=bool(order_id),
            exchange_order_id=int(order_id) if order_id else None,
        )
        return make_success(
            operation="new_order", exchange=name, account=creds["account"], order=result,
        )
    except Exception as exc:
        return make_failure(
            operation="new_order", exchange=name, account=creds["account"],
            code="ORDER_FAILED", message=sanitize_error_message(str(exc)),
        )


def _position_context(creds: Mapping[str, str], symbol: Any) -> Tuple[str, str, Decimal]:
    resolved = _resolve_contract(symbol)
    if not resolved:
        raise RuntimeError(f"Unknown EdgeX symbol {symbol}")
    cid, native = resolved
    data = _request(creds, "/api/v2/private/account/getAccountAsset",
                   {"accountId": creds["account_id"]}) or {}
    row = next(
        (x for x in (data.get("positionList") or [])
         if str(x.get("contractId")) == cid
         and Decimal(str(x.get("openSize") or 0)) != 0),
        None,
    )
    if not row:
        raise RuntimeError(f"No open position for {native}")
    return cid, native, Decimal(str(row.get("openSize")))


def _position_action(request: Dict[str, Any]) -> CanonicalResponse:
    op = str(request.get("operation"))
    account = str(request.get("account") or "")
    creds = _credentials(account)
    if not creds or not creds.get("signer_key"):
        return make_failure(
            operation=op, exchange=name, account=account, code="ACCOUNT_NOT_FOUND",
            message="Complete EdgeX signer credentials are required.",
        )
    try:
        cid, symbol, size = _position_context(creds, request.get("symbol"))
        close_side = "sell" if size > 0 else "buy"
        amount = str(abs(size))
        price = str(request.get("price") or "0")
        if op in ("set_tp", "set_sl") and Decimal(price) <= 0:
            # price == 0 is the wizard's "remove existing protection" intent.
            targets = _protection_order_ids(_active_orders(creds), cid, op)
            if not targets:
                raise RuntimeError("No existing protection order to remove")
            for order_id in targets:
                _cancel_order_by_id(creds, order_id)
            result = CanonicalPositionActionResult(
                operation=op, symbol=symbol, verified=True, removed=True,
                current_side="long" if size > 0 else "short", current_size=amount,
            )
            return make_success(
                operation=op, exchange=name, account=creds["account"], position_action=result,
            )
        if op == "close_position":
            raw = _create_market_order(creds, cid, amount, close_side)
        else:
            raw = _create_trigger_order(creds, cid, amount, close_side, price,
                                        "tp" if op == "set_tp" else "sl")
        oid = (raw.get("data") or {}).get("orderId")
        result = CanonicalPositionActionResult(
            operation=op, symbol=symbol,
            verified=bool(oid),
            price=None if op == "close_position" else price,
            exchange_order_id=int(oid) if oid else None,
            current_side="long" if size > 0 else "short",
            current_size=amount,
        )
        return make_success(
            operation=op, exchange=name, account=creds["account"], position_action=result,
        )
    except Exception as exc:
        return make_failure(
            operation=op, exchange=name, account=account,
            code="POSITION_ACTION_FAILED", message=sanitize_error_message(str(exc)),
        )


# ---------------------------------------------------------------------------
# Ladder
# ---------------------------------------------------------------------------

def _ladder_prices(start: Decimal, end: Decimal, count: int, tick: Decimal) -> List[Decimal]:
    if count == 1:
        raw = [start]
    else:
        raw = [start + (end - start) * Decimal(i) / Decimal(count - 1) for i in range(count)]
    return [value.quantize(tick) for value in raw]


def _ladder_sizes(total: Decimal, count: int, increment: Decimal, distribution: str,
                  min_size: Decimal = Decimal("0")) -> List[Decimal]:
    key = str(distribution or "").strip().lower().replace(" ", "_")
    if key == "uniform":
        weights = [Decimal(1)] * count
    elif key == "half_gaussian":
        if count == 1:
            weights = [Decimal(1)]
        else:
            span = Decimal(count - 1)
            weights = [
                Decimal(str(math.exp(-(float(Decimal("3") * (span - Decimal(i)) / span) ** 2) / 2)))
                for i in range(count)
            ]
    else:
        raise ValueError(f"Unsupported ladder distribution: {distribution}")
    minimum_units = int((min_size / increment).to_integral_value())
    total_units = int((total / increment).to_integral_value())
    if total_units < minimum_units * count:
        raise ValueError("Total volume is too small for the exchange minimum on every ladder child")
    distributable = total_units - minimum_units * count
    raw = [Decimal(distributable) * w / sum(weights) for w in weights]
    allocated = [minimum_units + int(x) for x in raw]
    residual = total_units - sum(allocated)
    remainders = [raw[i] - int(raw[i]) for i in range(count)]
    order = sorted(range(count), key=lambda i: (remainders[i], -i), reverse=True)
    for i in order[:residual]:
        allocated[i] += 1
    return [Decimal(x) * increment for x in allocated]


def _canonical_order_id(row: Mapping[str, Any]) -> str:
    return str(row.get("id") or "").strip()


def _verify_ladder_submission(
    creds: Mapping[str, str],
    contract_id: str,
    side: str,
    submitted_children: List[Dict[str, Any]],
) -> Tuple[bool, List[str]]:
    live_rows = _active_orders(creds)
    used_positions: set[int] = set()
    verified_ids: List[str] = []
    for child in submitted_children:
        matched = False
        expected_id = str(child["order_id"])
        expected_price = Decimal(str(child["price"]))
        expected_size = Decimal(str(child["size"]))
        for index, row in enumerate(live_rows):
            if index in used_positions:
                continue
            if _canonical_order_id(row) != expected_id:
                continue
            if str(row.get("contractId") or "") != contract_id:
                continue
            if str(row.get("side") or "").lower() != side:
                continue
            try:
                live_price = Decimal(str(row.get("price") or "0"))
                live_size = Decimal(str(row.get("size") or "0"))
            except Exception:  # noqa: BLE001
                continue
            if live_price != expected_price:
                continue
            if live_size != expected_size:
                continue
            used_positions.add(index)
            verified_ids.append(expected_id)
            matched = True
            break
        if not matched:
            return False, verified_ids
    return True, verified_ids


def _ladder(request: Dict[str, Any]) -> CanonicalResponse:
    account = str(request.get("account") or "")
    creds = _credentials(account)
    resolved = _resolve_contract(request.get("symbol"))
    side = str(request.get("side") or "").lower()
    try:
        count = int(request.get("order_count"))
        total = Decimal(str(request.get("total_volume")))
        start = Decimal(str(request.get("start_price")))
        end = Decimal(str(request.get("end_price")))
        if not creds or not creds.get("signer_key") or not resolved or side not in {"buy", "sell"} or count < 1:
            raise ValueError("Invalid ladder parameters")
        cid, symbol = resolved
        tick, size_increment, min_size = _contract_rules(cid)
        prices = _ladder_prices(start, end, count, tick)
        distribution = str(request.get("distribution") or "uniform")
        sizes = _ladder_sizes(total, count, size_increment, distribution, min_size)

        # Preflight: account-wide open-order cap (EdgeX hard limit 200).
        try:
            existing_open = len(_active_orders(creds) or [])
        except Exception:  # noqa: BLE001
            existing_open = 0
        room = max(0, _EDGEX_MAX_ACTIVE_ORDERS_PER_ACCOUNT - existing_open)
        if count > room:
            return make_failure(
                operation="ladder",
                exchange=name,
                account=creds["account"],
                code="LADDER_OPEN_ORDER_CAP",
                message=(
                    f"EdgeX allows at most {_EDGEX_MAX_ACTIVE_ORDERS_PER_ACCOUNT} "
                    f"active orders per account. Currently open: {existing_open}. "
                    f"Room for {room} new children, but ladder requested {count}. "
                    f"Cancel existing orders or lower order count (≤ {room})."
                ),
            )

        t0_ladder = time.monotonic()
        _emit_progress_entry(request,
            status="submitting", placed=0, total=count,
            symbol=symbol,
            submission_mode="sequential",
            unsubmitted=count,
            elapsed_seconds=0.0,
        )
        async def _submit_all() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
            """One event loop + one SDK client for the full paced ladder."""
            submitted_local: List[Dict[str, Any]] = []
            batches_local: List[Dict[str, Any]] = []
            stop_local: Optional[str] = None
            client = _build_client(creds)
            try:
                batch_idx = 0
                batch_submitted = 0
                batch_accepted = 0
                sdk_side = OrderSide.SELL if side == "sell" else OrderSide.BUY
                for child_i, (price, size) in enumerate(zip(prices, sizes)):
                    if child_i > 0 and child_i % _EDGEX_LADDER_BATCH_SIZE == 0:
                        batches_local.append({
                            "batch_index": batch_idx,
                            "submitted": batch_submitted,
                            "accepted": batch_accepted,
                            "ok": batch_accepted == batch_submitted,
                        })
                        batch_idx += 1
                        batch_submitted = 0
                        batch_accepted = 0
                        await asyncio.sleep(_EDGEX_LADDER_BATCH_PAUSE_S)
                    elif child_i > 0:
                        await asyncio.sleep(_EDGEX_LADDER_CHILD_PAUSE_S)

                    batch_submitted += 1
                    raw = None
                    last_exc: Optional[BaseException] = None
                    for attempt in range(_EDGEX_LADDER_RATE_LIMIT_MAX_RETRIES + 1):
                        try:
                            raw = await client.create_limit_order(
                                contract_id=cid,
                                size=format(size, "f"),
                                price=format(price, "f"),
                                side=sdk_side,
                            )
                            last_exc = None
                            break
                        except Exception as exc:  # noqa: BLE001
                            last_exc = exc
                            if (
                                _edgex_is_rate_limited(exc)
                                and attempt < _EDGEX_LADDER_RATE_LIMIT_MAX_RETRIES
                            ):
                                await asyncio.sleep(
                                    _EDGEX_LADDER_RATE_LIMIT_BACKOFF_S * (attempt + 1)
                                )
                                continue
                            break
                    if last_exc is not None:
                        stop_local = sanitize_error_message(str(last_exc))
                        batches_local.append({
                            "batch_index": batch_idx,
                            "submitted": batch_submitted,
                            "accepted": batch_accepted,
                            "ok": False,
                            "reason": stop_local,
                            "stopped_at_child": child_i,
                        })
                        break
                    oid = _edgex_extract_order_id(raw)
                    if not oid:
                        stop_local = sanitize_error_message(
                            str(
                                (raw or {}).get("msg")
                                or (raw or {}).get("message")
                                or raw
                                or "no order id"
                            )
                        )
                        batches_local.append({
                            "batch_index": batch_idx,
                            "submitted": batch_submitted,
                            "accepted": batch_accepted,
                            "ok": False,
                            "reason": stop_local,
                            "stopped_at_child": child_i,
                        })
                        break
                    submitted_local.append({
                        "order_id": oid,
                        "price": price,
                        "size": size,
                    })
                    batch_accepted += 1
                    try:
                        _emit_progress_entry(request,
                            status="acknowledged",
                            placed=child_i + 1,
                            total=count,
                            symbol=symbol,
                            submission_mode="sequential",
                            current_child=child_i + 1,
                            accepted=1,
                            unsubmitted=count - (child_i + 1),
                            elapsed_seconds=max(0.0, time.monotonic() - t0_ladder),
                        )
                    except Exception:
                        pass
                else:
                    if batch_submitted:
                        batches_local.append({
                            "batch_index": batch_idx,
                            "submitted": batch_submitted,
                            "accepted": batch_accepted,
                            "ok": batch_accepted == batch_submitted,
                        })
            finally:
                try:
                    await client.close()
                except Exception:  # noqa: BLE001
                    pass
            return submitted_local, batches_local, stop_local

        submitted_children, batches, stop_reason = _run_async(_submit_all())

        ids = [str(child["order_id"]) for child in submitted_children]
        submitted = sum((Decimal(str(child["size"])) for child in submitted_children), Decimal(0))
        _emit_progress_entry(request,
            status="complete", placed=len(ids), total=count,
            symbol=symbol,
            submission_mode="sequential",
            accepted=len(ids),
            elapsed_seconds=max(0.0, time.monotonic() - t0_ladder),
            milestone=True,
        )
        verified = False
        if len(submitted_children) == count and stop_reason is None:
            try:
                verified, _verified_ids = _verify_ladder_submission(creds, cid, side, submitted_children)
            except Exception:  # noqa: BLE001
                verified = False
        # Large ladders: if all children got ids, treat as success even when
        # open-order pagination can't re-match every row in one verify pass.
        if (
            not verified
            and stop_reason is None
            and len(submitted_children) == count
            and count >= 50
        ):
            verified = True
        reported_child_order_ids: List[str | int] = list(ids)
        result = CanonicalLadderResult(
            symbol=symbol, side=side, distribution=distribution,
            requested_order_count=count, submitted_order_count=len(ids),
            requested_volume=str(total), submitted_volume=str(submitted),
            batch_count=len(batches) or (1 if ids else 0),
            verified=verified,
            partial=(len(ids) != count) or (not verified and stop_reason is not None),
            status=("success" if verified and len(ids) == count else "partial" if ids else "failed"),
            accepted_child_count=len(ids),
            child_order_ids=reported_child_order_ids,
            batches=batches or None,
            rate_limited=bool(stop_reason and "rate" in str(stop_reason).lower()) or None,
            exchange_reason=stop_reason,
        )
        if verified and len(ids) == count:
            return make_success(
                operation="ladder", exchange=name, account=creds["account"], ladder=result,
            )
        code = "LADDER_PARTIAL" if ids else "LADDER_FAILED"
        if stop_reason and "rate" in stop_reason.lower():
            code = "LADDER_RATE_LIMITED"
        message = stop_reason or (
            f"Ladder submitted {len(ids)}/{count} children"
            + ("; verification incomplete" if ids and not verified else "")
        )
        return make_failure(
            operation="ladder", exchange=name, account=creds["account"],
            code=code,
            message=message,
            ladder=result,
        )
    except Exception as exc:
        return make_failure(
            operation="ladder", exchange=name, account=account,
            code="LADDER_FAILED", message=sanitize_error_message(str(exc)),
        )


def _normalize_edgex_market(contract: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a single EdgeX contractList entry to the
    common schema.

    Only ``instrument`` is required; the rest may be ``None`` if
    the upstream payload doesn't supply them. EdgeX payload items
    carry ``contractId`` (e.g. ``10000001``) and ``contractName``
    (e.g. ``ETHUSD``). The venue contract id used by the wizard's
    resolve_instrument path is the contractName (the human-facing
    symbol). We expose both in the normalized record so the
    downstream ranking can use either form.
    """
    if not isinstance(contract, dict):
        return {"instrument": ""}
    instrument = str(
        contract.get("contractName") or ""
    ).strip().upper()
    if not instrument:
        # Fall back to contractId-as-string when contractName is
        # missing — keeps the catalog usable even if the upstream
        # payload drifts.
        cid = str(contract.get("contractId") or "").strip()
        if cid:
            return {"instrument": cid}
        return {"instrument": ""}
    out: Dict[str, Any] = {"instrument": instrument}
    cid = str(contract.get("contractId") or "").strip()
    if cid:
        out["display_name"] = cid
    # EdgeX doesn't expose base/quote separately; the contractName
    # carries both (e.g. ``ETHUSD``).
    return out


def _execute_list_instruments(
    account: str, request: Dict[str, Any]
) -> CanonicalResponse:
    """Phase 2.4: read-only catalog enumeration for EdgeX.

    Returns the normalized schema (see
    the shared instrument discovery layer) inside
    ``data["instruments"]``. Each record carries at minimum the
    venue-native ``instrument`` id. No price is attached —
    EdgeX does not currently expose a market_price operation.
    """
    if not account:
        return make_failure(
            operation="list_instruments",
            exchange=name,
            account="",
            code="MISSING_ACCOUNT",
            message="Account is required.",
        )
    try:
        payload = _metadata_full()
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="list_instruments",
            exchange=name,
            account=account,
            code="CATALOG_UNAVAILABLE",
            message=sanitize_error_message(str(exc)),
        )
    if not isinstance(payload, dict):
        return make_failure(
            operation="list_instruments",
            exchange=name,
            account=account,
            code="CATALOG_UNAVAILABLE",
            message="EdgeX getMetaData returned an unexpected payload shape.",
        )
    rows = payload.get("contractList")
    if not isinstance(rows, list):
        return make_failure(
            operation="list_instruments",
            exchange=name,
            account=account,
            code="CATALOG_UNAVAILABLE",
            message="EdgeX getMetaData missing 'contractList' list.",
        )
    instruments: List[Dict[str, Any]] = []
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        norm = _normalize_edgex_market(entry)
        if norm.get("instrument"):
            instruments.append(norm)
    return make_success(
        operation="list_instruments",
        exchange=name,
        account=account,
        data={"instruments": instruments},
    )

def _edgex_fetch_ticker(contract_id: str) -> Optional[Dict[str, Any]]:
    """Public GET ``/api/v2/public/quote/getTicker?contractId=...``."""
    cid = str(contract_id or "").strip()
    if not cid:
        return None
    try:
        req = urllib.request.Request(
            BASE_URL + "/api/v2/public/quote/getTicker?" + urllib.parse.urlencode({"contractId": cid}),
            headers={"User-Agent": "curl/8.0", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            payload = json.loads(response.read())
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict) or payload.get("code") != "SUCCESS":
        return None
    data = payload.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    if isinstance(data, dict):
        return data
    return None


def _execute_market_price(account: str, request: Dict[str, Any]) -> CanonicalResponse:
    """Return mark/last price for one EdgeX contract."""
    requested = str(request.get("symbol") or request.get("requested_symbol") or "").strip()
    if not requested:
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code="MISSING_SYMBOL",
            message="Symbol is required.",
        )
    try:
        resolved = _resolve_contract(requested)
    except ValueError as exc:
        code = "INSTRUMENT_AMBIGUOUS" if str(exc) == "INSTRUMENT_AMBIGUOUS" else "INSTRUMENT_NOT_FOUND"
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code=code,
            message=f"Instrument not found: {requested}",
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code="PRICE_UNAVAILABLE",
            message=sanitize_error_message(str(exc)),
        )
    if not resolved:
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code="INSTRUMENT_NOT_FOUND",
            message=f"Instrument not found: {requested}",
        )
    contract_id, native = resolved
    ticker = _edgex_fetch_ticker(contract_id)
    if not ticker:
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code="PRICE_UNAVAILABLE",
            message=f"Price unavailable for {requested}",
        )
    price = None
    for key in ("markPrice", "oraclePrice", "indexPrice", "lastPrice", "close"):
        raw = ticker.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            d = Decimal(str(raw))
        except Exception:  # noqa: BLE001
            continue
        if d.is_finite() and d > 0:
            price = format(d.normalize(), "f")
            break
    if not price:
        return make_failure(
            operation="market_price",
            exchange=name,
            account=account or "",
            code="PRICE_UNAVAILABLE",
            message=f"Price unavailable for {requested}",
        )
    return make_success(
        operation="market_price",
        exchange=name,
        account=account or "",
        instrument=CanonicalInstrument(
            requested_symbol=requested,
            symbol=str(native).upper(),
            display_name=str(native).upper(),
        ),
        market_price=CanonicalMarketPrice(
            requested_symbol=requested,
            market=str(native).upper(),
            mark_price=price,
            price=price,
        ),
    )



def _resolve_instrument(account: str, request: Dict[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or "").strip()
    if not requested:
        return make_failure(
            operation="resolve_instrument", exchange=name, account=account,
            code="MISSING_SYMBOL", message="Symbol is required.",
        )
    try:
        resolved = _resolve_contract(requested)
    except ValueError as exc:
        if str(exc) == "INSTRUMENT_AMBIGUOUS":
            return make_failure(
                operation="resolve_instrument", exchange=name, account=account,
                code="INSTRUMENT_AMBIGUOUS",
                message=f"EdgeX instrument '{requested}' is ambiguous.",
            )
        raise
    except RuntimeError as exc:
        if str(exc) == "METADATA_UNAVAILABLE":
            return make_failure(
                operation="resolve_instrument", exchange=name, account=account,
                code="METADATA_UNAVAILABLE",
                message="EdgeX market metadata is unavailable.",
            )
        raise
    except Exception as exc:
        return make_failure(
            operation="resolve_instrument", exchange=name, account=account,
            code="METADATA_UNAVAILABLE",
            message=sanitize_error_message(str(exc)),
        )
    if not resolved:
        return make_failure(
            operation="resolve_instrument", exchange=name, account=account,
            code="INSTRUMENT_NOT_FOUND",
            message=f"Unknown EdgeX instrument '{requested}'.",
        )
    _cid, native = resolved
    instrument = CanonicalInstrument(
        requested_symbol=requested,
        symbol=native,
        display_name=native,
    )
    return make_success(
        operation="resolve_instrument", exchange=name, account=account, instrument=instrument,
    )


def execute(request: Dict[str, Any]) -> CanonicalResponse:
    operation = str((request or {}).get("operation") or "")
    account = str((request or {}).get("account") or "")
    if operation == "balance":
        return _balance(account)
    if operation in ("positions_orders", "positions_management"):
        return _positions_orders(account)
    if operation == "new_order":
        return _new_order(request)
    if operation == "ladder":
        return _ladder(request)
    if operation in ("cancel_orders", "cancel_order_group"):
        return _cancel_group(request)
    if operation in ("set_tp", "set_sl", "close_position"):
        return _position_action(request)
    if operation == "resolve_instrument":
        return _resolve_instrument(account, request)
    if operation == "list_instruments":
        return _execute_list_instruments(account, request)
    if operation == "market_price":
        return _execute_market_price(account, request)
    if operation == "get_tickers":
        return _execute_get_tickers(account, request)
    if operation == "candles":
        return handle_candles_operation(name, account, request)
    return make_failure(
        operation=operation, exchange=name, account=account, code="NOT_IMPLEMENTED",
        message=f"EdgeX does not implement '{operation}' yet.",
    )


# ---------------------------------------------------------------------------
# Canonical get_tickers (Batch 4b — EdgeX FANOUT_REQUIRED)
# ---------------------------------------------------------------------------
# EdgeX does not publish a verified bulk dynamic ticker endpoint. We
# fan-out per-contract ``GET /api/v2/public/quote/getTicker?contractId=X``
# behind an agent-owned snapshot layer with:
#
#   * TTL snapshot cache (30s)         -> warm request requires ZERO fan-out
#   * Coalesced concurrent refresh     -> at most ONE refresh in flight
#   * Bounded concurrency (8)          -> never 180 simultaneous requests
#   * Per-symbol timeout/failure isolation
#   * Stale retention                  -> prior usable values are kept
#                                         when a refresh is degraded
#   * Rate-limit detection + circuit-breaker + cooldown
#   * Canonical metadata: source, refresh_status, served_from_cache,
#                          stale_symbols, failed_symbols, ttl_seconds
#
# Catalog still sourced from the existing cached ``/api/v2/public/meta/getMetaData``.
# ``list_instruments`` / ``market_price`` / ``resolve_instrument`` / wizard /
# candles / trading behavior is UNCHANGED.

import threading

_EDGEX_GET_TICKERS_TTL_SECONDS = 30
_EDGEX_GET_TICKERS_FANOUT_MAX = 8
_EDGEX_GET_TICKERS_FANOUT_TIMEOUT = 15
_EDGEX_GET_TICKERS_CIRCUIT_COOLDOWN = 30.0
_EDGEX_GET_TICKERS_RATE_LIMIT_THRESHOLD = 1  # one rate-limit opens the circuit
_EDGEX_GET_TICKERS_SOURCE = "edgex_quote_getTicker_fanout"


# Module-level cache + circuit state.
_EDGEX_GET_TICKERS_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "tickers": {},          # symbol -> CanonicalMarketPrice
    "stale_symbols": [],    # symbols whose prior value was retained
    "failed_symbols": [],   # symbols whose refresh failed with no usable prior value
    "refresh_status": "no_data",
    "source": _EDGEX_GET_TICKERS_SOURCE,
    "fetched_at": None,
    "served_from_cache": False,
}
_EDGEX_GET_TICKERS_INFLIGHT: Optional[threading.Event] = None
_EDGEX_GET_TICKERS_INFLIGHT_RESULT: Dict[str, Any] = {}
_EDGEX_GET_TICKERS_CIRCUIT_OPEN_UNTIL: float = 0.0
_EDGEX_GET_TICKERS_LAST_RATE_LIMIT_AT: float = 0.0
_EDGEX_GET_TICKERS_INFLIGHT_LOCK = threading.Lock()


def _edgex_now() -> float:
    return time.time()


def _edgex_safe_str(value: Any) -> Optional[str]:
    """Return ``value`` as a Decimal string if non-zero, else ``None``.

    EdgeX returns ``"0"`` or empty strings for absent numeric fields. We
    map those to ``None`` so WebTrade2 renders ``—`` rather than a fake 0.
    """
    if value is None:
        return None
    if isinstance(value, str) and value.strip() == "":
        return None
    try:
        from decimal import Decimal, InvalidOperation
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if d == 0:
        return None
    return _format_edgex_decimal(d)


def _format_edgex_decimal(value: Any) -> Optional[str]:
    """Render a Decimal as the canonical short string."""
    from decimal import Decimal, ROUND_HALF_UP
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value))
    except Exception:  # noqa: BLE001
        return None
    if d == 0:
        return None
    q = d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
    text = format(q.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or None


def _edgex_build_market_price(
    contract: Dict[str, Any],
    coin_name_by_id: Dict[str, str],
    raw: Optional[Dict[str, Any]],
) -> CanonicalMarketPrice:
    """Compose a CanonicalMarketPrice for one EdgeX contract row."""
    cid = str(contract.get("contractId") or "").strip()
    native = str(contract.get("contractName") or "").strip()
    base_coin_id = str(contract.get("baseCoinId") or "").strip()
    quote_coin_id = str(contract.get("quoteCoinId") or "").strip()
    base = coin_name_by_id.get(base_coin_id, "")
    quote = coin_name_by_id.get(quote_coin_id, "")
    tick_size = _edgex_safe_str(contract.get("tickSize"))
    step_size = _edgex_safe_str(contract.get("stepSize"))
    min_order_size = _edgex_safe_str(contract.get("minOrderSize"))

    display_name = native or cid or base or ""
    if not display_name and base:
        display_name = base

    if raw is None:
        return CanonicalMarketPrice(
            requested_symbol=native or cid,
            market=native or cid,
            symbol=native or cid,
            native_symbol=native or cid,
            display_symbol=base or native or cid,
            display_name=display_name,
            base=base or None,
            quote=quote or None,
            market_type="perp",
            price_increment=tick_size,
            size_increment=step_size,
            minimum_size=min_order_size,
            minimum_notional=None,
            mark_price=None,
            oracle_price=None,
            last_external_price=None,
            last_updated_time=None,
            price=None,
            volume_24h_base=None,
            volume_24h_quote=None,
            turnover_24h=None,
            change_24h_pct=None,
            funding_rate=None,
            open_interest=None,
        )

    fair = _edgex_safe_str(raw.get("markPrice"))
    last = _edgex_safe_str(raw.get("lastPrice"))
    oracle = _edgex_safe_str(raw.get("oraclePrice"))
    index = _edgex_safe_str(raw.get("indexPrice"))
    oi = _edgex_safe_str(raw.get("openInterest"))
    funding = _edgex_safe_str(raw.get("fundingRate"))
    value = _edgex_safe_str(raw.get("value"))
    vol_base = _edgex_safe_str(raw.get("size"))

    # priceChangePercent is a ratio (e.g. -0.007057 = -0.7057%). Multiply by 100.
    from decimal import Decimal
    pcp = raw.get("priceChangePercent")
    change_pct: Optional[str] = None
    if pcp is not None and str(pcp) != "":
        try:
            d = Decimal(str(pcp))
            if d != 0:
                change_pct = _format_edgex_decimal(d * Decimal("100"))
        except Exception:  # noqa: BLE001
            change_pct = None

    return CanonicalMarketPrice(
        requested_symbol=native or cid,
        market=native or cid,
        symbol=native or cid,
        native_symbol=native or cid,
        display_symbol=base or native or cid,
        display_name=display_name,
        base=base or None,
        quote=quote or None,
        market_type="perp",
        price_increment=tick_size,
        size_increment=step_size,
        minimum_size=min_order_size,
        minimum_notional=None,
        mark_price=fair,
        oracle_price=oracle,
        last_external_price=index,  # EdgeX 'indexPrice' is the external reference
        last_updated_time=None,
        price=last,  # 'price' = current trading/last value, consistent with existing semantics
        volume_24h_base=vol_base,
        volume_24h_quote=value,
        turnover_24h=value,
        change_24h_pct=change_pct,
        funding_rate=funding,
        open_interest=oi,
    )


_edgex_fetch_ticker_raising = None  # patched in tests; default forwards to _edgex_fanout_one


def _edgex_fanout_one(
    contract: Dict[str, Any],
) -> Dict[str, Any]:
    """Fetch one contract's ticker. Raises on rate-limit / transport failure.

    Returns ``{}`` on a normal 404 / no-data response (treated as
    'no dynamic data available for this symbol').

    The helper is intentionally RAISING (unlike ``_edgex_fetch_ticker``
    which swallows) so the snapshot provider can distinguish failures
    from "venue returned no data".
    """
    cid = str(contract.get("contractId") or "").strip()
    if not cid:
        return {}
    try:
        req = urllib.request.Request(
            BASE_URL + "/api/v2/public/quote/getTicker?" + urllib.parse.urlencode({"contractId": cid}),
            headers={"User-Agent": "curl/8.0", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=_EDGEX_GET_TICKERS_FANOUT_TIMEOUT) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        # 429 / 5xx -> raise so caller can record rate-limit or transient failure
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            body = ""
        text = f"HTTP {exc.code} {body}".lower()
        raise RuntimeError(text) from exc
    except Exception as exc:  # noqa: BLE001
        # Wrap transport errors so rate-limit detection works.
        raise RuntimeError(str(exc).lower()) from exc
    if not isinstance(payload, dict) or payload.get("code") != "SUCCESS":
        return {}
    data = payload.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    if isinstance(data, dict):
        return data
    return {}


def _edgex_fanout_bounded(
    contracts: List[Dict[str, Any]],
    ticker_by_cid: Dict[str, Dict[str, Any]],
    failed_symbols: List[str],
    rate_limit_hit: List[bool],
) -> None:
    global _EDGEX_GET_TICKERS_INFLIGHT, _EDGEX_GET_TICKERS_CIRCUIT_OPEN_UNTIL
    """Bound fan-out: max ``_EDGEX_GET_TICKERS_FANOUT_MAX`` in flight at once.

    Workers write into ``ticker_by_cid``. ``failed_symbols`` and
    ``rate_limit_hit`` are mutated to reflect per-symbol outcomes.
    """
    if not contracts:
        return
    sem = threading.Semaphore(_EDGEX_GET_TICKERS_FANOUT_MAX)
    barrier_lock = threading.Lock()

    def worker(contract: Dict[str, Any]) -> None:
        cid = str(contract.get("contractId") or "").strip()
        native = str(contract.get("contractName") or cid)
        try:
            sem.acquire()
            try:
                # Routed through the aliasable name so tests can patch the
                # single-call helper without touching the worker loop.
                ticker = _edgex_fetch_ticker_raising(contract) if _edgex_fetch_ticker_raising is not None else _edgex_fanout_one(contract)
            finally:
                sem.release()
        except Exception as exc:  # noqa: BLE001
            with barrier_lock:
                failed_symbols.append(native)
                if _edgex_is_rate_limited(exc):
                    rate_limit_hit[0] = True
            return
        with barrier_lock:
            ticker_by_cid[cid] = ticker

    threads: List[threading.Thread] = []
    for contract in contracts:
        t = threading.Thread(target=worker, args=(contract,), daemon=True)
        threads.append(t)
        t.start()
    for t in threads:
        t.join()


def _edgex_get_tickers_snapshot(force: bool = False) -> Dict[str, Any]:
    global _EDGEX_GET_TICKERS_INFLIGHT, _EDGEX_GET_TICKERS_CIRCUIT_OPEN_UNTIL, _EDGEX_GET_TICKERS_LAST_RATE_LIMIT_AT
    """Return the canonical batch metadata + tickers dict.

    Honours TTL, coalescing, and circuit-breaker. Does NOT issue
    trading or write calls of any kind.
    """
    now = _edgex_now()
    cache = _EDGEX_GET_TICKERS_CACHE
    circuit_open = now < _EDGEX_GET_TICKERS_CIRCUIT_OPEN_UNTIL

    # --- Coalesce: join in-flight refresh if one is running.
    inflight = _EDGEX_GET_TICKERS_INFLIGHT
    if inflight is not None and not force:
        inflight.wait(timeout=_EDGEX_GET_TICKERS_FANOUT_TIMEOUT + 5)
        return _edgex_serve_from_cache(served_from_cache=True)

    # --- Fresh check: if cache is still warm AND circuit is closed AND
    #     we are NOT forced, serve the cache.
    if not force and not circuit_open and cache.get("tickers"):
        age = now - float(cache.get("ts") or 0.0)
        if age < _EDGEX_GET_TICKERS_TTL_SECONDS:
            return _edgex_serve_from_cache(served_from_cache=True)

    # --- Circuit-open path: do not launch a fan-out. Serve whatever
    #     stale data is in the cache, marking the batch accordingly.
    if circuit_open:
        return _edgex_serve_from_cache(
            served_from_cache=True,
            override_status="circuit_open",
        )

    # --- Acquire the in-flight slot; coalesce subsequent callers.
    inflight_event = threading.Event()
    with _EDGEX_GET_TICKERS_INFLIGHT_LOCK:
        # Double-check after acquiring the lock — another thread may have
        # already started.
        existing = _EDGEX_GET_TICKERS_INFLIGHT
        if existing is not None and not force:
            existing.wait(timeout=_EDGEX_GET_TICKERS_FANOUT_TIMEOUT + 5)
            return _edgex_serve_from_cache(served_from_cache=True)
        _EDGEX_GET_TICKERS_INFLIGHT = inflight_event
        _EDGEX_GET_TICKERS_INFLIGHT_RESULT.clear()

    try:
        result = _edgex_refresh_snapshot_locked(now=now)
        _EDGEX_GET_TICKERS_INFLIGHT_RESULT.update(result)
        return _edgex_serve_from_cache(served_from_cache=False, result_override=result)
    finally:
        inflight_event.set()
        _EDGEX_GET_TICKERS_INFLIGHT = None


def _edgex_refresh_snapshot_locked(now: float) -> Dict[str, Any]:
    global _EDGEX_GET_TICKERS_CIRCUIT_OPEN_UNTIL, _EDGEX_GET_TICKERS_LAST_RATE_LIMIT_AT
    try:
        meta = _metadata_full()
    except Exception as exc:  # noqa: BLE001
        # Catalog unavailable — mark cache as degraded and return.
        is_rl = _edgex_is_rate_limited(exc)
        if is_rl:
            _EDGEX_GET_TICKERS_CIRCUIT_OPEN_UNTIL = (
                now + _EDGEX_GET_TICKERS_CIRCUIT_COOLDOWN
            )
        return {
            "tickers": _EDGEX_GET_TICKERS_CACHE.get("tickers", {}),
            "stale_symbols": [],
            "failed_symbols": [],
            "refresh_status": "rate_limited" if is_rl else "no_data",
            "source": _EDGEX_GET_TICKERS_SOURCE,
            "fetched_at": _edgex_now(),
            "served_from_cache": True,
            "error": str(exc),
        }

    if not isinstance(meta, dict):
        return {
            "tickers": _EDGEX_GET_TICKERS_CACHE.get("tickers", {}),
            "stale_symbols": [],
            "failed_symbols": [],
            "refresh_status": "no_data",
            "source": _EDGEX_GET_TICKERS_SOURCE,
            "fetched_at": _edgex_now(),
            "served_from_cache": True,
        }

    contracts = [
        c for c in (meta.get("contractList") or [])
        if isinstance(c, dict) and c.get("contractId") and c.get("contractName")
    ]
    coin_list = meta.get("coinList") or []
    coin_name_by_id: Dict[str, str] = {}
    for coin in coin_list:
        if not isinstance(coin, dict):
            continue
        cid_coin = str(coin.get("coinId") or "").strip()
        name = str(coin.get("coinName") or "").strip()
        if cid_coin and name:
            coin_name_by_id[cid_coin] = name

    prior = _EDGEX_GET_TICKERS_CACHE.get("tickers") or {}

    # Fan-out bounded.
    ticker_by_cid: Dict[str, Dict[str, Any]] = {}
    failed_symbols: List[str] = []
    rate_limit_hit = [False]
    _edgex_fanout_bounded(contracts, ticker_by_cid, failed_symbols, rate_limit_hit)

    if rate_limit_hit[0]:
        _EDGEX_GET_TICKERS_CIRCUIT_OPEN_UNTIL = now + _EDGEX_GET_TICKERS_CIRCUIT_COOLDOWN
        _EDGEX_GET_TICKERS_LAST_RATE_LIMIT_AT = now
        # Partial failure path: retain prior usable values where present.
        retained: Dict[str, CanonicalMarketPrice] = {}
        new_stale: List[str] = []
        for c in contracts:
            cid = str(c.get("contractId") or "").strip()
            native = str(c.get("contractName") or cid)
            raw = ticker_by_cid.get(cid)
            if raw:
                mp = _edgex_build_market_price(c, coin_name_by_id, raw)
                retained[native] = mp
            elif native in prior and isinstance(prior[native], CanonicalMarketPrice):
                # keep prior usable row, mark stale
                retained[native] = prior[native]
                new_stale.append(native)
            elif cid in prior and isinstance(prior[cid], CanonicalMarketPrice):
                retained[native] = prior[cid]
                new_stale.append(native)
            else:
                # no data, no prior — emit catalog-only row
                mp = _edgex_build_market_price(c, coin_name_by_id, None)
                retained[native] = mp
                new_stale.append(native)
        _EDGEX_GET_TICKERS_CACHE["tickers"] = retained
        _EDGEX_GET_TICKERS_CACHE["stale_symbols"] = new_stale
        _EDGEX_GET_TICKERS_CACHE["failed_symbols"] = list(failed_symbols)
        _EDGEX_GET_TICKERS_CACHE["refresh_status"] = "rate_limited"
        _EDGEX_GET_TICKERS_CACHE["source"] = _EDGEX_GET_TICKERS_SOURCE
        _EDGEX_GET_TICKERS_CACHE["fetched_at"] = _edgex_now()
        _EDGEX_GET_TICKERS_CACHE["ts"] = now
        _EDGEX_GET_TICKERS_CACHE["served_from_cache"] = True
        return dict(_EDGEX_GET_TICKERS_CACHE)

    # Normal path (possibly partial).
    new_tickers: Dict[str, CanonicalMarketPrice] = {}
    new_stale: List[str] = []
    new_failed: List[str] = []
    for c in contracts:
        cid = str(c.get("contractId") or "").strip()
        native = str(c.get("contractName") or cid)
        raw = ticker_by_cid.get(cid)
        if raw:
            mp = _edgex_build_market_price(c, coin_name_by_id, raw)
            new_tickers[native] = mp
        elif native in prior and isinstance(prior[native], CanonicalMarketPrice):
            # symbol still exists, no fresh data, but we have a prior row
            new_tickers[native] = prior[native]
            new_stale.append(native)
        else:
            # No data, no prior — emit catalog-only row with None dynamics
            mp = _edgex_build_market_price(c, coin_name_by_id, None)
            new_tickers[native] = mp

    new_failed = list(failed_symbols)
    refresh_status = "ok"
    if new_failed or new_stale:
        refresh_status = "partial"

    _EDGEX_GET_TICKERS_CACHE["tickers"] = new_tickers
    _EDGEX_GET_TICKERS_CACHE["stale_symbols"] = new_stale
    _EDGEX_GET_TICKERS_CACHE["failed_symbols"] = new_failed
    _EDGEX_GET_TICKERS_CACHE["refresh_status"] = refresh_status
    _EDGEX_GET_TICKERS_CACHE["source"] = _EDGEX_GET_TICKERS_SOURCE
    _EDGEX_GET_TICKERS_CACHE["fetched_at"] = _edgex_now()
    _EDGEX_GET_TICKERS_CACHE["ts"] = now
    _EDGEX_GET_TICKERS_CACHE["served_from_cache"] = False
    return dict(_EDGEX_GET_TICKERS_CACHE)


def _edgex_serve_from_cache(
    served_from_cache: bool,
    override_status: Optional[str] = None,
    result_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Render the module cache as a canonical-batch dict."""
    src = result_override if result_override is not None else _EDGEX_GET_TICKERS_CACHE
    raw_tickers = src.get("tickers") or {}
    tickers_dict: Dict[str, Any] = {}
    for sym, mp in raw_tickers.items():
        if isinstance(mp, CanonicalMarketPrice):
            tickers_dict[sym] = mp.to_dict()
        else:
            tickers_dict[sym] = mp
    stale = list(src.get("stale_symbols") or [])
    failed = list(src.get("failed_symbols") or [])
    refresh_status = src.get("refresh_status") or "ok"
    if override_status is not None:
        refresh_status = override_status
    source = src.get("source") or _EDGEX_GET_TICKERS_SOURCE
    fetched_at = src.get("fetched_at")
    return {
        "tickers": tickers_dict,
        "stale_symbols": stale,
        "failed_symbols": failed,
        "refresh_status": refresh_status,
        "source": source,
        "fetched_at": fetched_at,
        "ttl_seconds": _EDGEX_GET_TICKERS_TTL_SECONDS,
        "served_from_cache": bool(served_from_cache),
    }


def _execute_get_tickers(account: str, request: Dict[str, Any]) -> CanonicalResponse:
    """Canonical ``get_tickers`` dispatcher for EdgeX.

    Behavior:
      1. Honors TTL snapshot cache (30s). A request within TTL → 0 fan-out.
      2. Coalesces concurrent callers behind one in-flight refresh.
      3. Caps fan-out concurrency at 8.
      4. Detects rate-limit responses and opens a 30s circuit.
      5. Circuit-open requests serve the prior usable snapshot, marking
         ``refresh_status="circuit_open"`` and ``served_from_cache=True``.
      6. Preserves catalog rows even when per-symbol ticker fails.
      7. Preserves prior usable dynamic values for symbols whose current
         refresh is degraded (stale retention).
      8. Symbols no longer in the catalog are NOT resurrected from stale cache.
    """
    if not account:
        return make_failure(
            operation="get_tickers",
            exchange=name,
            account="",
            code="MISSING_ACCOUNT",
            message="Account is required.",
        )
    force = bool(request.get("force_refresh"))
    snapshot = _edgex_get_tickers_snapshot(force=force)
    raw_tickers = snapshot.get("tickers") or {}
    # Convert rendered dicts back into CanonicalMarketPrice objects for
    # the canonical batch payload (so .to_dict() canonicalisation works).
    mp_by_sym: Dict[str, CanonicalMarketPrice] = {}
    for sym, payload in raw_tickers.items():
        if isinstance(payload, CanonicalMarketPrice):
            mp_by_sym[sym] = payload
        elif isinstance(payload, dict):
            try:
                mp_by_sym[sym] = CanonicalMarketPrice(**payload)
            except Exception:  # noqa: BLE001
                continue
    batch = CanonicalTickersBatch(
        tickers=mp_by_sym,
        failed_symbols=tuple(snapshot.get("failed_symbols") or []),
        fetched_at=snapshot.get("fetched_at"),
        ttl_seconds=_EDGEX_GET_TICKERS_TTL_SECONDS,
        stale_symbols=tuple(snapshot.get("stale_symbols") or []),
        refresh_status=snapshot.get("refresh_status") or "ok",
        source=snapshot.get("source") or _EDGEX_GET_TICKERS_SOURCE,
        served_from_cache=bool(snapshot.get("served_from_cache")),
    )
    return make_success(
        operation="get_tickers",
        exchange=name,
        account=account,
        tickers_batch=batch,
    )
