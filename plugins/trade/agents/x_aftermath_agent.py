"""Aftermath Finance native perpetuals agent for the /trade stack.

Configured accounts are discovered from the existing env contract:

- AFTERMATH_<ALIAS>_AGENT_ADDRESS
- AFTERMATH_<ALIAS>_AGENT_PRIVATEKEY
- AFTERMATH_<ALIAS>_ACCOUNT_ID

This module uses Aftermath's native perpetuals REST API only.  The agent does
not import Python ccxt and deliberately avoids Aftermath's compatibility
endpoint family.

Safety: native write operations are wired as transaction-build DRY_RUNs unless
``dry_run=False`` is explicitly passed. LIVE transaction signing/submission is
not attempted without a verified Sui signing stack in this runtime.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timezone
import urllib.error
import urllib.request
from base64 import b64decode, b64encode
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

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
    make_failure,
    make_success,
    normalize_balance,
    sanitize_error_message,
)

from ._sui_signer import SuiSigner, SuiSigningError
from ._aftermath_sui_transport import (
    AFTERMATH_SUI_DIRECT_MAX_ORDERS_PER_PTB,
    artifact_public_fields,
    filter_new_live_orders,
    honor_retry_after,
    load_signed_transaction,
    map_events_to_children,
    note_retry_after,
    order_ids_from_live,
    persist_signed_transaction,
    signing_digest_b58,
    submission_transport,
    sui_intent_signing_digest,
    sui_transaction_digest_b58,
)

logger = logging.getLogger(__name__)

name = "aftermath"
DEFAULT_API_BASE = "https://aftermath.finance"
API_TIMEOUT_SECONDS = 25
_ALIAS_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SUI_ADDRESS_PATTERN = re.compile(r"^0x[a-fA-F0-9]{64}$")
_REQUIRED_SUFFIXES = ("_AGENT_ADDRESS", "_AGENT_PRIVATEKEY", "_ACCOUNT_ID")
_PRICE_SCALE = Decimal("1000000000")
_SIZE_SCALE = Decimal("1000000000")
_USDC_COLLATERAL_COIN_TYPE = "0xdba34672e30cb065b1f93e3ab55318768fd6fef66c15942c9f7cb846e2f900e7::usdc::USDC"
# Sui GraphQL is the only supported submission path: the public JSON-RPC
# endpoint on fullnode.mainnet.sui.io now answers -32601 ("JSON-RPC on
# public fullnodes has been deprecated. Please migrate to gRPC or GraphQL").
SUI_GRAPHQL_URL = "https://graphql.mainnet.sui.io/graphql"
# Gas payment for a self-funded native transaction.
SUI_GAS_PRICE = 1000
SUI_GAS_BUDGET = 100000000
# The budget can never exceed the wallet's SUI balance: the fullnode reserves
# the FULL budget up front ("the transaction requires X but only Y is
# available"), so an oversized budget is rejected even when the real cost is
# a fraction of it. The balance is read at submit time and the budget is
# clamped to it.
SUI_GAS_BUDGET_MIN = 1000000
SUI_GAS_BUDGET_RESERVE = 1000000
# createOrders PTBs pay gas from SIP-58 address balance, not Coin<SUI> objects.
# Live 10-order batches reserved ~6.34e6 MIST; keep a small cushion.
AFTERMATH_SUI_DIRECT_GAS_BUDGET_MIST_PER_10 = 6_500_000
AFTERMATH_SUI_DIRECT_GAS_SAFETY_BUFFER = 1.25
AFTERMATH_PRE_EXECUTION_GAS_TOKENS = (
    "insufficient address balance",
    "invalid withdraw reservation",
    "wallet sui balance is too low",
    "insufficient_sui_address_balance",
)
_KNOWN_MARKET_SYMBOLS: Dict[str, str] = {
    "0x05b5c3bea84c4b8f33cf592d899008336dcbae8c9c6c75b2f8e7b8f7878744c1": "BTC",
    "0x143b0900a15a11af9764119ea7b72a25756484a60ad21024ed79325231ed7a9c": "DRAM",
    "0x69f182c8d2cf3e128fe6073242e9ad62af57e71ca3069647b496399cf30ae0db": "ETH",
    "0x3071216e5e9c07a4cebd3b3d3b9789ef76da44a8cfd2928292fd9f16dc7ce502": "GOOGL",
    "0x98accf0e005744bebabb894f17972ab0b2ae0b415452f31a1ba7e4548edba43c": "HYPE",
    "0x164773ec0aa7a04f0882800a36cd7f8bdbd8f1d850bfdc6e82fa0fd923b178ad": "IOVA",
    "0x057643bb31a32339169e16671b43178df4a727d1bb18f1cd269ab33126d0eeaf": "LIT",
    "0x59c1c2bf2ed158b14e283d4d4801a68a6038387e8f103d2b2279a55f1d53b8d3": "XRP",
    "0xabc5065cf350f65da0c7b9245db4ed5f14ffa0119f950c2a6dcd8c3839c80ce3": "INTC",
    "0x7b302ca4ed5a96654612fd94363a925f7c71dfa9678d4ab4e10ae8825941a5c0": "LLY",
    "0x791bbd6bbb5a65932022b710034be4f8b95f1046ac5fcd0bb3a059a35ff84c62": "MU",
    "0xa4cd7737ad09d4e6c8377b7efa88258ef13d5ded76021579ae40418f4207dd23": "MON",
    "0x70519b6e514f78c266dec5f5406bc8ba953ee0941490181bcc7e31d6798999f8": "NVDA",
    "0xd75e8847ef3b3ad1da28c95f662fc1fea7178fee1eb565e7696e4f2147db9bb1": "PUMP",
    "0x5072ccd95e6ff7bd724f89aa8b8dc58d31f09a93467ef7b694e9f24c50a1e49a": "SOL",
    "0x0d54c8e8d642d6c30412c48553628d9a91e2eb7e8f4e806bcb953c14cd1f5020": "SPCX",
    "0xa97dacdd972a0414363290ec5752cb93ac47443c3e7710df145cc7f337575002": "SUI",
    "0x5dd43224d7fbf4e726ecd03e4eb620094d7a37d356f85734714ebaceb08211ee": "TSLA",
    "0x6ab09dbe631656de5a7c7e6b2a5f3d2fef9bf326b77c01a43995bbcf5062a5f2": "US500",
    "0xdd5a6622612d131f90b114ba5f8c84e3ed75b4b40e9de8479a875e228940bcf6": "WTI",
    "0x38aca7076576e5f656e601ab34a55de2e66b7056a5652d16120671c7115b4057": "XAG",
    "0xd57ae2c981c6fbf49870319ccfca4762721aaf6ea8ea7ce8fd038f74a552e664": "XAUT",
    "0x435987c9e1b8f61a4cdfa220751b3324ebf5a7bfd1250b25c79412a71a20392f": "ZEC",
}
_SYMBOL_TO_MARKET_ID: Dict[str, str] = {symbol: market_id for market_id, symbol in _KNOWN_MARKET_SYMBOLS.items()}

_AFTERMATH_WRITE_LOG_PATH = Path(os.environ.get("AFTERMATH_WRITE_LOG_PATH") or "/root/.hermes/cache/aftermath/aftermath-write-diagnostics.jsonl")
_LADDER_IN_FLIGHT: set[str] = set()
_SUI_SIGNED_TX_RESUBMIT_IDEMPOTENT = (
    "Sui executeTransaction of identical signed TransactionData is digest-idempotent, "
    "but Aftermath HTTP 502 is returned by the submit proxy and does not leave those "
    "signed bytes available. Aftermath clientOrderId is a caller tag scoped to "
    "(marketId, accountId) and is not unique on-chain, so it is not an idempotency key. "
    "After an ambiguous submit without a digest, only an authoritative open-order match "
    "may confirm the child. Absence from open orders or history does not authorize a "
    "fresh submission."
)


def _sanitize_write_log_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        redacted: Dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text in {
                "private_key", "privateKey", "signature", "signatures", "transactionBytes",
                "signingDigest", "txKind", "tx_kind", "sponsorSignature", "bytes",
            }:
                if item in (None, ""):
                    redacted[key_text] = item
                else:
                    redacted[key_text] = f"[REDACTED:{len(str(item))}chars]"
            else:
                redacted[key_text] = _sanitize_write_log_value(item)
        return redacted
    if isinstance(value, list):
        return [_sanitize_write_log_value(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_write_log_value(item) for item in value]
    return value


def _append_aftermath_write_log(entry: Mapping[str, Any]) -> None:
    try:
        _AFTERMATH_WRITE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = dict(entry)
        record["utc_timestamp"] = datetime.now(timezone.utc).isoformat()
        with _AFTERMATH_WRITE_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_sanitize_write_log_value(record), separators=(",", ":"), ensure_ascii=False))
            handle.write("\n")
    except Exception:  # noqa: BLE001
        logger.debug("Aftermath write diagnostics log failed", exc_info=True)


def _symbol_lookup_key(value: Any) -> str:
    text = str(value or "").strip().upper().replace("-", "").replace("/", "")
    for suffix in ("PERP", "USDT", "USDC", "USD"):
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
            break
    return text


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
            value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        values[key] = value
    return values


def _combined_env(prefix: str = "AFTERMATH_") -> Dict[str, str]:
    values: Dict[str, str] = {}
    for key, value in os.environ.items():
        if key.startswith(prefix):
            values[key] = (value or "").strip()
    for key, value in _load_dotenv_values(_hermes_home() / ".env").items():
        if key.startswith(prefix):
            values.setdefault(key, (value or "").strip())
    return values


def _read_env(name_: str) -> str:
    live = os.environ.get(name_, "").strip()
    if live:
        return live
    return _load_dotenv_values(_hermes_home() / ".env").get(name_, "").strip()


def _api_base() -> str:
    return (_read_env("AFTERMATH_API_BASE") or DEFAULT_API_BASE).rstrip("/")


def _discover_accounts() -> List[str]:
    env_values = _combined_env("AFTERMATH_")
    grouped: Dict[str, Dict[str, str]] = {}
    for key, value in env_values.items():
        if not value or not key.startswith("AFTERMATH_"):
            continue
        remainder = key[len("AFTERMATH_"):]
        field = None
        alias = ""
        for suffix in _REQUIRED_SUFFIXES:
            if remainder.endswith(suffix):
                alias = remainder[: -len(suffix)]
                field = suffix[1:]
                break
        if field is None or not alias or not _ALIAS_PATTERN.match(alias):
            continue
        grouped.setdefault(alias, {})[field] = value

    valid: List[str] = []
    for alias, fields in grouped.items():
        address = fields.get("AGENT_ADDRESS", "").strip()
        private_key = fields.get("AGENT_PRIVATEKEY", "").strip()
        account_id = fields.get("ACCOUNT_ID", "").strip()
        if address and private_key and account_id and _SUI_ADDRESS_PATTERN.match(address):
            valid.append(alias.lower())
    return sorted(valid)


def list_accounts() -> List[str]:
    return _discover_accounts()


def capabilities() -> List[str]:
    return [
        "balance",
        "ladder_capacity",
        "positions_orders",
        "positions_management",
        "new_order",
        "ladder",
        "cancel_orders",
        "cancel_order_group",
        "close_position",
        "set_tp",
        "set_sl",
        "cancel_stop_orders",
        "set_leverage",
        "resolve_instrument",
        "list_instruments",
        "market_price",
    ]


def _lookup_credentials(account: str) -> Optional[Dict[str, str]]:
    alias = str(account or "").strip().upper()
    if not alias or not _ALIAS_PATTERN.match(alias):
        return None
    env_values = _combined_env("AFTERMATH_")
    address = env_values.get(f"AFTERMATH_{alias}_AGENT_ADDRESS", "").strip()
    private_key = env_values.get(f"AFTERMATH_{alias}_AGENT_PRIVATEKEY", "").strip()
    account_id = env_values.get(f"AFTERMATH_{alias}_ACCOUNT_ID", "").strip()
    if not address or not private_key or not account_id:
        return None
    if not _SUI_ADDRESS_PATTERN.match(address):
        return None
    return {
        "account": alias.lower(),
        "address": address,
        "private_key": private_key,
        "account_id": _strip_bigint(account_id),
        "base_url": _api_base(),
    }


def _redact_credentials(message: str, credentials: Optional[Dict[str, str]] = None) -> str:
    sanitized = sanitize_error_message(str(message or ""))
    if credentials:
        secret = str(credentials.get("private_key") or "").strip()
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED_PRIVATE_KEY]")
    return sanitized


def _strip_bigint(value: Any) -> str:
    text = "" if value is None else str(value).strip()
    return text[:-1] if text.endswith("n") else text


def _bigint(value: Any) -> str:
    text = _strip_bigint(value)
    return f"{text}n" if text and not text.startswith("0x") else text


def _decimal(value: Any, default: str = "0") -> Decimal:
    if value is None or value == "":
        value = default
    if isinstance(value, float):
        # Native Aftermath responses can use JSON NaN for inactive rows.
        if value != value or value in (float("inf"), float("-inf")):
            value = default
        return Decimal(str(value))
    text = _strip_bigint(value)
    if text.lower() in {"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
        text = default
    return Decimal(text)


def _money(value: Any) -> str:
    return str(_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _display_2(value: Any) -> str:
    return _money(value)


def _display_decimal(value: Any) -> str:
    d = _decimal(value)
    return format(d.normalize(), "f") if d else "0"


def _format_step(value: Any, step: Optional[Any], *, rounding=ROUND_HALF_UP) -> str:
    d = _decimal(value)
    if step is None or str(step).strip() == "":
        return _display_decimal(d)
    q = _decimal(step)
    if q <= 0:
        return _display_decimal(d)
    rounded = (d / q).to_integral_value(rounding=rounding) * q
    text = format(rounded.normalize(), "f") if rounded else "0"
    step_text = format(q.normalize(), "f")
    places = len(step_text.split(".", 1)[1]) if "." in step_text else 0
    if places > 0:
        return f"{rounded:.{places}f}"
    return text


def _display_price(value: Any, market: Optional[Mapping[str, Any]] = None) -> str:
    return _format_step(value, _price_increment(market or {}))


def _display_size_for_market(value: Any, market: Optional[Mapping[str, Any]] = None) -> str:
    return _format_step(value, _size_increment(market or {}))


def _scaled(value: Any, scale: Decimal) -> str:
    d = _decimal(value)
    if not d.is_finite() or d < 0:
        raise ValueError("numeric value must be non-negative and finite")
    return str(int((d * scale).to_integral_value(rounding=ROUND_HALF_UP)))


def _native_price(value: Any) -> str:
    return _scaled(value, _PRICE_SCALE)


def _native_size(value: Any) -> str:
    return _scaled(value, _SIZE_SCALE)


def _post_json(credentials: Dict[str, str], path: str, payload: Dict[str, Any]) -> Any:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    url = f"{credentials['base_url'].rstrip('/')}{path}"
    request = urllib.request.Request(
        url,
        method="POST",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Hermes-TradeDesk/1.0",
        },
    )
    status = None
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", None)
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        try:
            error_body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            error_body = ""
        retry_after = ""
        try:
            retry_after = str((exc.headers or {}).get("Retry-After") or "").strip()
        except Exception:  # noqa: BLE001
            retry_after = ""
        suffix = f" Retry-After: {retry_after}" if retry_after else ""
        raise RuntimeError(f"Aftermath HTTP {exc.code} on {path}: {error_body[:500]}{suffix}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Aftermath request failed on {path}: {exc.reason}") from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Aftermath response was not valid JSON") from exc
    if any(marker in path for marker in ("/build/", "/submit/", "/transactions/")):
        digest_value = None
        correlation_value = ""
        if isinstance(parsed, Mapping):
            digest_value = parsed.get("signingDigest") or parsed.get("digest") or parsed.get("txDigest")
            raw_hint = parsed.get("transactionBytes") or parsed.get("txKind") or parsed.get("tx_kind")
            if raw_hint:
                try:
                    correlation_value = hashlib.sha256(str(raw_hint).encode("utf-8")).hexdigest()
                except Exception:  # noqa: BLE001
                    correlation_value = ""
        _append_aftermath_write_log(
            {
                "operation": path.rstrip("/").split("/")[-1],
                "endpoint": path,
                "http_status": status,
                "correlation_id": correlation_value,
                "transaction_digest": str(digest_value) if digest_value is not None else "",
                "request": _sanitize_write_log_value(payload),
                "response": _sanitize_write_log_value(parsed),
            }
        )
    return parsed


def _account_positions(credentials: Dict[str, str]) -> Dict[str, Any]:
    payload = _post_json(
        credentials,
        "/api/perpetuals/accounts/positions",
        {"accountIds": [_bigint(credentials["account_id"])]},
    )
    if not isinstance(payload, dict):
        raise RuntimeError("Aftermath positions response was not an object")
    accounts = payload.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        raise RuntimeError("Aftermath positions response did not include the configured account")
    matches = [row for row in accounts if isinstance(row, dict)
               and _strip_bigint(row.get("accountId")) == credentials["account_id"]]
    if len(matches) != 1:
        raise RuntimeError("Aftermath positions response did not uniquely identify the configured account")
    return matches[0]


def _markets(credentials: Dict[str, str], market_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    payload = _post_json(credentials, "/api/perpetuals/markets", {"marketIds": market_ids or []})
    if not isinstance(payload, dict):
        return []
    rows = payload.get("markets") or payload.get("orderbooks") or payload.get("data") or []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _all_markets(credentials: Dict[str, str]) -> List[Dict[str, Any]]:
    payload = _post_json(credentials, "/api/perpetuals/all-markets", {"collateralCoinType": _USDC_COLLATERAL_COIN_TYPE})
    if not isinstance(payload, dict):
        return []
    rows = payload.get("markets") or []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _market_id(row: Mapping[str, Any]) -> str:
    return str(row.get("marketId") or row.get("objectId") or row.get("id") or "").strip()


def _market_params(row: Mapping[str, Any]) -> Mapping[str, Any]:
    params = row.get("marketParams")
    return params if isinstance(params, Mapping) else {}


def _increment_from_params(row: Mapping[str, Any], key: str) -> Optional[str]:
    params = _market_params(row)
    raw = params.get(key)
    if raw is None:
        return None
    scale = params.get("scalingFactor")
    try:
        value = _decimal(raw) * _decimal(scale if scale is not None else "1")
    except Exception:
        return None
    return _display_decimal(value) if value > 0 else None


def _price_increment(row: Mapping[str, Any]) -> Optional[str]:
    return _increment_from_params(row, "tickSize")


def _size_increment(row: Mapping[str, Any]) -> Optional[str]:
    return _increment_from_params(row, "lotSize")


def _quantize_floor(value: Decimal, increment: Decimal) -> Decimal:
    """Floor ``value`` to the nearest multiple of ``increment``.

    Aftermath rejects child prices that are not multiples of ``tickSize`` and
    child sizes that are not multiples of ``lotSize``. We use floor (not round)
    so a child can never be created larger than the wizard-requested total.
    """
    if increment <= 0:
        return value
    n = (value / increment).to_integral_value(rounding=ROUND_FLOOR)
    return n * increment


def _market_prices(credentials: Dict[str, str], market_ids: List[str]) -> Dict[str, Any]:
    try:
        payload = _post_json(credentials, "/api/perpetuals/markets/prices", {"marketIds": market_ids})
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _symbol_from_market_id(market_id: Any) -> str:
    text = str(market_id or "").strip()
    if not text:
        return "UNKNOWN"
    if text in _KNOWN_MARKET_SYMBOLS:
        return _KNOWN_MARKET_SYMBOLS[text]
    # Object ids are not human friendly; preserve a short stable suffix if no metadata is known.
    return text if not text.startswith("0x") else f"{text[:6]}…{text[-4:]}"


def _market_symbol(row: Mapping[str, Any]) -> str:
    params = _market_params(row)
    base_asset = str(params.get("baseAssetSymbol") or "").strip().upper()
    if base_asset.endswith("USD") and len(base_asset) > 3:
        return base_asset[:-3]
    if base_asset:
        return base_asset
    for key in ("symbol", "marketSymbol", "name", "displayName", "baseAssetSymbol", "baseSymbol"):
        value = row.get(key)
        if value:
            return str(value)
    market = row.get("market")
    if isinstance(market, dict):
        return _market_symbol(market)
    return _symbol_from_market_id(_market_id(row))


def _find_market(credentials: Dict[str, str], symbol: str) -> Dict[str, Any]:
    requested = str(symbol or "").strip()
    if not requested:
        raise ValueError("Missing symbol")
    all_rows: Optional[List[Dict[str, Any]]] = None

    def search_all(wanted_id: str = "", wanted_symbol: str = "") -> Optional[Dict[str, Any]]:
        nonlocal all_rows
        if all_rows is None:
            all_rows = _all_markets(credentials)
        wanted_key = _symbol_lookup_key(wanted_symbol) if wanted_symbol else ""
        for row in all_rows:
            mid = _market_id(row)
            sym_key = _symbol_lookup_key(_market_symbol(row))
            if wanted_id and mid == wanted_id:
                return dict(row)
            if wanted_key and wanted_key == sym_key:
                return dict(row)
        return None

    if requested.startswith("0x"):
        found = search_all(wanted_id=requested)
        if found:
            return found
        rows = _markets(credentials, [requested])
        return rows[0] if rows else {"marketId": requested, "symbol": _symbol_from_market_id(requested)}
    wanted_key = _symbol_lookup_key(requested)
    known_id = _SYMBOL_TO_MARKET_ID.get(wanted_key)
    if known_id:
        found = search_all(wanted_id=known_id)
        if found:
            return found
        rows = _markets(credentials, [known_id])
        return rows[0] if rows else {"marketId": known_id, "symbol": wanted_key}
    found = search_all(wanted_symbol=requested)
    if found:
        return found
    wanted = wanted_key
    for row in _markets(credentials):
        mid = _market_id(row)
        names = {_symbol_lookup_key(_market_symbol(row)), mid.upper()}
        if wanted in names or any(name.startswith(wanted) for name in names):
            data = dict(row)
            data.setdefault("marketId", mid)
            return data
    raise ValueError(f"Aftermath market '{requested}' was not found")


def _position_symbol(position: Mapping[str, Any]) -> str:
    return _symbol_from_market_id(position.get("marketId"))


def _position_side(size: Decimal) -> str:
    return "long" if size >= 0 else "short"


def _uleb128(value: int) -> bytes:
    encoded = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        encoded.append(byte | 0x80 if value else byte)
        if not value:
            return bytes(encoded)


def _terms_auth(credentials: Mapping[str, str]) -> Dict[str, str]:
    message = b"Aftermath Terms and Conditions"
    digest = hashlib.blake2b(
        bytes((3, 0, 0)) + _uleb128(len(message)) + message,
        digest_size=32,
    ).digest()
    signature = SuiSigner(credentials["private_key"]).serialized_user_signature(digest)
    return {
        "walletAddress": credentials["address"],
        "bytes": b64encode(message).decode(),
        "signature": signature,
    }


def _numeric_account_id(credentials: Mapping[str, str]) -> str:
    value = str(credentials["account_id"]).rstrip("n")
    if not value.isdigit():
        raise ValueError("Aftermath account_id must be numeric")
    return f"{value}n"


# --------------------------------------------------------------------------
# Sui transaction assembly for NATIVE Aftermath transactions.
#
# Aftermath's native `/api/perpetuals/account/transactions/*` routes return a
# bare base64 `TransactionKind`; the official SDK turns that into a full
# Sui `Transaction` locally (`Transaction.fromKind`), adds gas, and submits
# it to a fullnode itself. There is no Aftermath endpoint that wraps or
# relays a signed native transaction, so the client has to do the Sui side.
#
# The BCS layout below was validated byte-for-byte against @mysten/sui
# v3.0.1 (the official SDK): the assembled TransactionData bytes and the
# resulting signing digest are identical.
#
#   TransactionData (enum, variant 0 = V1)
#     kind:       TransactionKind  (raw bytes from Aftermath)
#     sender:     Address           (32 bytes)
#     gasData:    GasData { payment: Vec<ObjectRef>, owner: Address,
#                          price: u64, budget: u64 }
#     expiration: TransactionExpiration (0 = None)
#
#   ObjectRef { objectId: Address(32), version: u64, digest: ObjectDigest }
#   ObjectDigest is a BCS byteVector, so it carries a ULEB128 length prefix.
# --------------------------------------------------------------------------

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58decode(text: str) -> bytes:
    """Decode a Sui base58 string into its raw bytes.

    Sui encodes object digests as base58 of 32 raw bytes; the encoding drops
    leading zero bytes, so the decoded length can be shorter than 32 and must
    be left-padded back to 32 bytes.
    """
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("empty base58 value")
    number = 0
    for char in raw:
        index = _B58_ALPHABET.find(char)
        if index < 0:
            raise ValueError(f"invalid base58 character {char!r}")
        number = number * 58 + index
    body = b"" if number == 0 else number.to_bytes((number.bit_length() + 7) // 8, "big")
    leading = 0
    for char in raw:
        if char == "1":
            leading += 1
        else:
            break
    decoded = b"\x00" * leading + body
    if len(decoded) > 32:
        raise ValueError("base58 value is longer than 32 bytes")
    return b"\x00" * (32 - len(decoded)) + decoded


def _sui_address_bytes(address: str) -> bytes:
    text = str(address or "").strip()
    if not text.startswith("0x") or len(text) != 66:
        raise ValueError(f"invalid Sui address {text!r}")
    try:
        return bytes.fromhex(text[2:])
    except ValueError as exc:
        raise ValueError(f"invalid Sui address {text!r}") from exc


def _bcs_option_u64(value: Optional[int]) -> bytes:
    """BCS Option<u64>: 0 = None, 1 = Some(value)."""
    if value is None:
        return b"\x00"
    return b"\x01" + int(value).to_bytes(8, "little")


def _sui_valid_during(
    min_epoch: int,
    max_epoch: int,
    chain_b58: str,
    nonce: int,
) -> bytes:
    """BCS ValidDuring expiration.

    ``ValidDuring { minEpoch: Option<u64>, maxEpoch: Option<u64>,
    minTimestamp: Option<u64>, maxTimestamp: Option<u64>,
    chain: ObjectDigest, nonce: u32 }``
    """
    digest = _b58decode(chain_b58)
    return (
        _bcs_option_u64(min_epoch)
        + _bcs_option_u64(max_epoch)
        + _bcs_option_u64(None)
        + _bcs_option_u64(None)
        + _uleb128(len(digest))
        + digest
        + int(nonce).to_bytes(4, "little")
    )


def _assemble_balance_gas_transaction_data(
    kind_bytes: bytes,
    *,
    sender: str,
    chain_b58: str,
    min_epoch: int,
    max_epoch: int,
    nonce: int,
    gas_price: int,
    gas_budget: int,
) -> bytes:
    """Build BCS TransactionData using Sui's ADDRESS-BALANCE gas mode.

    The native Aftermath SL/TP transaction calls ``0x2::coin::redeem_funds``,
    which pays gas from the sender's Sui *balance* rather than from a coin
    object. Sui requires that mode to use an empty gas payment list plus a
    ``ValidDuring`` expiration (the official SDK enforces the same rule in
    ``src/transactions/resolve.ts``).

    Validated byte-for-byte against @mysten/sui v3.0.1.
    """
    gas_data = (
        _uleb128(0)  # payment: Vec<ObjectRef>, empty (address-balance gas)
        + _sui_address_bytes(sender)
        + int(gas_price).to_bytes(8, "little")
        + int(gas_budget).to_bytes(8, "little")
    )
    # TransactionExpiration enum: 0=None, 1=Epoch, 2=ValidDuring, 3=Validity
    expiration = b"\x02" + _sui_valid_during(
        min_epoch, max_epoch, chain_b58, nonce
    )
    data_v1 = kind_bytes + _sui_address_bytes(sender) + gas_data + expiration
    return b"\x00" + data_v1  # TransactionData enum variant index 0 = V1


def _sui_intent_digest(transaction_data: bytes) -> bytes:
    """Sui signing digest: blake2b-256 over intent(0,0,0) || bcs(TransactionData)."""
    return hashlib.blake2b(
        bytes((0, 0, 0)) + transaction_data, digest_size=32
    ).digest()


def _sui_sui_balance_parts(address: str) -> Optional[Dict[str, int]]:
    """Read Coin<SUI> vs SIP-58 address-balance vs total, in MIST.

    Returns ``None`` when the balance cannot be read.
    """
    query = (
        'query($a: SuiAddress!) { address(address: $a) { '
        'balance(coinType: "0x2::sui::SUI") { '
        'coinBalance addressBalance totalBalance } } }'
    )
    try:
        body = _sui_graphql(query, {"a": address})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Sui SUI balance read failed: %s", type(exc).__name__)
        return None
    balance = ((body.get("data") or {}).get("address") or {}).get("balance") or {}

    def _mist(key: str) -> Optional[int]:
        raw = balance.get(key)
        if raw is None or raw == "":
            return None
        try:
            return int(str(raw))
        except (TypeError, ValueError):
            return None

    coin = _mist("coinBalance")
    address_balance = _mist("addressBalance")
    total = _mist("totalBalance")
    if coin is None and address_balance is None and total is None:
        return None
    return {
        "coin": int(coin or 0),
        "address": int(address_balance if address_balance is not None else (total or 0)),
        "total": int(total if total is not None else int(coin or 0) + int(address_balance or 0)),
    }


def _sui_balance_mist(address: str) -> Optional[int]:
    """Spendable SUI for address-balance gas, in MIST.

    ``Coin<SUI>`` objects are not usable when ``gasFromAddressBalance`` is set.
    """
    parts = _sui_sui_balance_parts(address)
    if parts is None:
        return None
    return int(parts["address"])


def _parse_tx_gas_budget_mist(tx_bytes: bytes, sender: str) -> Optional[int]:
    """Read ``gasBudget`` from address-balance TransactionData when possible."""
    try:
        owner = bytes.fromhex(str(sender).lower().removeprefix("0x").zfill(64))
    except ValueError:
        return None
    if len(owner) != 32 or len(tx_bytes) < 49:
        return None
    idx = tx_bytes.find(owner)
    while idx != -1:
        if idx >= 1 and tx_bytes[idx - 1] == 0 and idx + 48 <= len(tx_bytes):
            price = int.from_bytes(tx_bytes[idx + 32 : idx + 40], "little")
            budget = int.from_bytes(tx_bytes[idx + 40 : idx + 48], "little")
            if 0 < price < 10**8 and 0 < budget < 10**12:
                return budget
        idx = tx_bytes.find(owner, idx + 1)
    return None


def _sui_direct_reserved_mist(order_count: int) -> int:
    """Conservative reservation for sequential sui_direct batches."""
    n = max(0, int(order_count))
    if n <= 0:
        return 0
    batch = _ladder_batch_size()
    n_batches = (n + batch - 1) // batch
    per = max(
        2_000_000,
        (AFTERMATH_SUI_DIRECT_GAS_BUDGET_MIST_PER_10 * min(batch, 10) + 9) // 10,
    )
    buffered = int(n_batches * per * AFTERMATH_SUI_DIRECT_GAS_SAFETY_BUFFER)
    return max(per, buffered)


def _insufficient_sui_address_balance_message(
    address: str,
    required_mist: int,
    parts: Mapping[str, int],
) -> str:
    required_sui = required_mist / 1_000_000_000
    available_sui = int(parts.get("address") or 0) / 1_000_000_000
    coin_sui = int(parts.get("coin") or 0) / 1_000_000_000
    return (
        f"Hermes signer {address} has {available_sui:.9f} SUI in its SIP-58 "
        f"address balance but this transaction reserves {required_sui:.9f} SUI. "
        f"Owned Coin<SUI> objects ({coin_sui:.9f} SUI) cannot pay gas while "
        f"Aftermath builds with gasFromAddressBalance=true. Slush / Aftermath UI "
        f"SUI is a different address and is not used. Fund this signer with "
        f"sui::coin::send_funds (address balance), not TransferObjects."
    )


def _ensure_sui_address_balance_covers_gas(address: str, required_mist: int) -> None:
    """Raise before executeTransaction when address-balance gas cannot cover the budget."""
    if required_mist <= 0 or not address:
        return
    parts = _sui_sui_balance_parts(address)
    if parts is None:
        logger.warning("Skipping SUI address-balance preflight; balance read failed")
        return
    if int(parts["address"]) >= int(required_mist):
        return
    raise RuntimeError(
        _insufficient_sui_address_balance_message(address, required_mist, parts)
    )


def _validate_sui_direct_ladder_gas(
    credentials: Mapping[str, str],
    pending_order_count: int,
) -> Optional[CanonicalResponse]:
    if submission_transport() != "sui_direct":
        return None
    required = _sui_direct_reserved_mist(pending_order_count)
    address = str(credentials.get("address") or "")
    if not address or required <= 0:
        return None
    parts = _sui_sui_balance_parts(address)
    if parts is None:
        return None
    if int(parts["address"]) >= required:
        return None
    return make_failure(
        operation="ladder",
        exchange=name,
        account=credentials.get("account", ""),
        code="INSUFFICIENT_SUI_ADDRESS_BALANCE",
        message=_insufficient_sui_address_balance_message(address, required, parts),
    )


def _sui_gas_budget(address: str) -> int:
    """Return a gas budget the wallet can actually cover.

    The fullnode reserves the whole budget before execution, so a budget above
    the wallet's balance is rejected outright. Clamp to the balance less a
    small reserve, and keep a sane floor for very small balances.
    """
    budget = int(SUI_GAS_BUDGET)
    balance = _sui_balance_mist(address)
    if balance is None:
        return budget
    available = balance - SUI_GAS_BUDGET_RESERVE
    if available < SUI_GAS_BUDGET_MIN:
        raise RuntimeError(
            "wallet SUI balance is too low to cover a native transaction "
            f"({balance} MIST available, {SUI_GAS_BUDGET_MIN} MIST minimum)"
        )
    return min(budget, available)


def _sui_graphql(query: str, variables: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Run a query/mutation against the Sui GraphQL endpoint."""
    payload = {"query": query, "variables": dict(variables or {})}
    request = urllib.request.Request(
        SUI_GRAPHQL_URL,
        method="POST",
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            detail = ""
        raise RuntimeError(f"Sui GraphQL HTTP {exc.code}: {detail[:300]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Sui GraphQL request failed: {exc.reason}") from exc
    if isinstance(body, dict) and body.get("errors"):
        raise RuntimeError(f"Sui GraphQL error: {json.dumps(body['errors'])[:300]}")
    return body if isinstance(body, dict) else {}


def _sui_epoch_info() -> Dict[str, Any]:
    """Read the current epoch and chain identifier (needed for ValidDuring)."""
    query = "{ chainIdentifier epoch { epochId } }"
    body = _sui_graphql(query)
    data = body.get("data") or {}
    chain = str(data.get("chainIdentifier") or "")
    epoch = ((data.get("epoch") or {}) or {}).get("epochId")
    if not chain or epoch is None:
        raise RuntimeError("Sui GraphQL did not return epoch/chain information")
    return {"chain_identifier": chain, "epoch": int(epoch)}


def _execute_sui_transaction(transaction_data: bytes, signature_b64: str | Sequence[str]) -> Dict[str, Any]:
    """Submit a signed Sui transaction via GraphQL executeTransaction.

    The schema's ``effects.status`` is the ``ExecutionStatus`` enum, so it is
    selected without a sub-selection.
    """
    sigs = [signature_b64] if isinstance(signature_b64, str) else [str(s) for s in signature_b64]
    mutation = """
    mutation($tx: Base64!, $sigs: [Base64!]!) {
      executeTransaction(transactionDataBcs: $tx, signatures: $sigs) {
        effects {
          status
          digest
          executionError { message }
        }
      }
    }
    """
    body = _sui_graphql(
        mutation,
        {"tx": b64encode(transaction_data).decode(), "sigs": sigs},
    )
    return body.get("data") or {}


def _stop_orders_for_markets(
    credentials: Dict[str, str],
    market_ids: Sequence[str],
    *,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """Read authenticated on-chain SL/TP orders for the requested markets."""
    selected = sorted({str(value).strip() for value in market_ids if str(value).strip()})
    if not selected:
        return []
    try:
        response = _post_json(
            credentials,
            "/api/perpetuals/account/stop-order-datas",
            {
                "accountId": _numeric_account_id(credentials),
                **_terms_auth(credentials),
                "marketIds": selected,
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Aftermath stop-order read failed: %s", _redact_credentials(str(exc), credentials))
        if strict:
            raise
        return []
    rows = response.get("stopOrderDatas") if isinstance(response, Mapping) else None
    if not isinstance(rows, list):
        if strict:
            raise RuntimeError("Aftermath stop-order read returned an unexpected payload")
        return []
    return [row for row in rows if isinstance(row, dict)]


def _active_protection_orders(
    stop_orders: Sequence[Mapping[str, Any]],
    *,
    market_id: str,
    position_side: str,
) -> List[Mapping[str, Any]]:
    closing_side = 1 if position_side == "long" else 0
    matched = []
    for order in stop_orders:
        if str(order.get("marketId") or "") != market_id:
            continue
        state = order.get("orderState")
        if not isinstance(state, Mapping) or "active" not in state:
            continue
        try:
            side = int(order.get("side"))
        except (TypeError, ValueError):
            continue
        if side != closing_side or not isinstance(order.get("slTp"), Mapping):
            continue
        matched.append(order)
    return sorted(matched, key=lambda row: str(row.get("objectId") or ""))


def _protection_price(
    orders: Sequence[Mapping[str, Any]],
    field: str,
) -> Tuple[Optional[str], Optional[int]]:
    values = []
    for order in orders:
        details = order.get("slTp")
        value = details.get(field) if isinstance(details, Mapping) else None
        if value is not None:
            values.append(_display_decimal(_decimal(value)))
    return (values[0], len(values)) if values else (None, None)


def _canonical_positions(
    account_obj: Mapping[str, Any],
    *,
    stop_orders: Sequence[Mapping[str, Any]] = (),
) -> List[CanonicalPosition]:
    positions: List[CanonicalPosition] = []
    for row in account_obj.get("positions") or []:
        if not isinstance(row, dict):
            continue
        size = _decimal(row.get("baseAssetAmount"), "0")
        if size == 0:
            continue
        market_id = str(row.get("marketId") or "")
        side = _position_side(size)
        protection = _active_protection_orders(
            stop_orders,
            market_id=market_id,
            position_side=side,
        )
        tp, tp_count = _protection_price(protection, "takeProfitPrice")
        sl, sl_count = _protection_price(protection, "stopLossPrice")
        positions.append(
            CanonicalPosition(
                symbol=_position_symbol(row),
                side=side,
                size=_display_2(abs(size)),
                entry_price=_display_2(row.get("entryPrice")),
                pnl=_money(row.get("unrealizedPnlUsd")),
                tp=tp,
                sl=sl,
                tp_count=tp_count,
                sl_count=sl_count,
                exchange_instrument=market_id,
                mark=None,
            )
        )
    return positions


def _pending_orders_for_market(
    credentials: Dict[str, str],
    market_id: str,
    *,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """Return CCXT-shaped open-order rows for one market on this account.

    Aftermath's native ``/api/perpetuals/accounts/positions`` payload only
    carries ``orderId / side / currentSize / initialSize`` inside
    ``positions[i].pendingOrders`` — no price field. The price/size details
    live behind ``/api/ccxt/myPendingOrders`` which takes
    ``{ accountNumber, chId }`` (the human account number, not the capability
    object id, and the market id).

    Returns the list of order dicts (each carrying ``price``, ``remaining``,
    ``amount``, ``side``, ``type``, ``id``, ``status``, ``symbol``).
    """
    if not market_id:
        return []
    body = {"accountNumber": int(credentials["account_id"]), "chId": market_id}
    try:
        response = _post_json(credentials, "/api/ccxt/myPendingOrders", body)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Aftermath myPendingOrders failed for market %s: %s",
            market_id[:14] + "…",
            _redact_credentials(str(exc), credentials),
        )
        if strict:
            raise
        return []
    if isinstance(response, list):
        return [r for r in response if isinstance(r, dict)]
    if isinstance(response, dict):
        for key in ("orders", "pendingOrders", "data", "result"):
            rows = response.get(key)
            if isinstance(rows, list):
                return [r for r in rows if isinstance(r, dict)]
    return []


def _canonical_order_groups(
    account_obj: Mapping[str, Any],
    credentials: Optional[Mapping[str, str]] = None,
) -> List[CanonicalOrderGroup]:
    """Build canonical order groups from native + CCXT pending-order data.

    Aftermath nests price-less pending orders inside each position row
    (``orderId / side / currentSize / initialSize``); the actual price/
    remaining/amount live behind ``/api/ccxt/myPendingOrders``, which is
    queried per market if ``credentials`` is provided.
    """
    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for pos in account_obj.get("positions") or []:
        if not isinstance(pos, dict):
            continue
        market_id = str(pos.get("marketId") or "")
        symbol = _position_symbol(pos)
        # Prefer the rich CCXT-shaped rows from /api/ccxt/myPendingOrders; fall
        # back to the position-embedded pendingOrders only if CCXT returns
        # nothing (e.g. credentials omitted during unit testing).
        ccxt_orders = (
            _pending_orders_for_market(dict(credentials), market_id)
            if credentials else []
        )
        if ccxt_orders:
            orders = ccxt_orders
        else:
            orders = pos.get("pendingOrders") or []
        for order in orders:
            if not isinstance(order, dict):
                continue
            # CCXT-shaped row → use price/remaining/amount directly.
            if "price" in order or "remaining" in order:
                side = str(order.get("side") or "").lower()
                if side not in {"buy", "sell"}:
                    # numeric encoding fallback
                    side_num = order.get("side")
                    side = "buy" if str(side_num) in {"0", "bid", "buy"} else "sell"
                price = _decimal(order.get("price"), "0")
                size = abs(_decimal(order.get("remaining"), "0"))
                order_id = str(order.get("id") or order.get("orderId") or "")
            else:
                # Position-embedded (price-less) row → keep legacy decoding.
                side_num = order.get("side")
                side = "buy" if str(side_num) in {"0", "bid", "buy"} else "sell"
                price = _decimal(
                    order.get("price") or order.get("limitPrice") or order.get("triggerPrice"),
                    "0",
                )
                raw_size = order.get("size") or order.get("baseAssetAmount") or order.get("remainingSize")
                if raw_size is None:
                    raw_size = order.get("currentSize") or order.get("initialSize")
                    size = abs(_decimal(raw_size, "0") / _SIZE_SCALE) if raw_size is not None else Decimal("0")
                else:
                    size = abs(_decimal(raw_size, "0"))
                order_id = str(order.get("orderId") or "")
            key = (market_id, side)
            item = groups.setdefault(
                key,
                {"symbol": symbol, "side": side, "count": 0,
                 "size": Decimal("0"), "notional": Decimal("0"),
                 "prices": [], "ids": []},
            )
            item["count"] += 1
            item["size"] += size
            item["notional"] += size * price
            item["prices"].append(price)
            if order_id:
                item["ids"].append(order_id)
    result: List[CanonicalOrderGroup] = []
    for item in groups.values():
        total_size = item["size"] or Decimal("0")
        prices = item["prices"] or [Decimal("0")]
        vwap = (item["notional"] / total_size) if total_size else Decimal("0")
        result.append(
            CanonicalOrderGroup(
                symbol=item["symbol"],
                side=item["side"],
                order_count=int(item["count"]),
                total_size=_display_decimal(total_size),
                vwap=_display_decimal(vwap),
                min_price=_display_decimal(min(prices)),
                max_price=_display_decimal(max(prices)),
                order_ids=item["ids"] or None,
            )
        )
    return result


def _balance(credentials: Dict[str, str]) -> CanonicalResponse:
    obj = _account_positions(credentials)
    market_ids = [str(row.get("marketId") or "") for row in obj.get("positions") or [] if isinstance(row, Mapping)]
    stop_orders = _stop_orders_for_markets(credentials, market_ids, strict=True)
    equity = _decimal(obj.get("totalEquityUsd"), "0")
    available = _decimal(obj.get("availableCollateralUsd", obj.get("availableCollateral")), "0")
    used = max(Decimal("0"), equity - available)
    positions = _canonical_positions(obj, stop_orders=stop_orders)
    order_groups = _canonical_order_groups(obj, credentials)
    return make_success(
        operation="balance",
        exchange=name,
        account=credentials["account"],
        balance=normalize_balance(equity, "USD"),
        portfolio_summary=CanonicalPortfolioSummary(
            account_value=_money(equity),
            withdrawable=_money(available),
            margin_used=_money(used),
            total_position_value=_money(sum((abs(_decimal(p.size)) * _decimal(p.entry_price) for p in positions), Decimal("0"))),
            unit="USD",
        ),
        positions=positions,
        open_order_count=sum(g.order_count for g in order_groups),
        order_groups=order_groups,
        data={"account_id": credentials["account_id"], "source": "native_perpetuals"},
    )


def _positions_orders(credentials: Dict[str, str], operation: str = "positions_orders") -> CanonicalResponse:
    obj = _account_positions(credentials)
    market_ids = [str(row.get("marketId") or "") for row in obj.get("positions") or [] if isinstance(row, Mapping)]
    stop_orders = _stop_orders_for_markets(credentials, market_ids, strict=True)
    order_groups = _canonical_order_groups(obj, credentials)
    return make_success(
        operation=operation,
        exchange=name,
        account=credentials["account"],
        positions=_canonical_positions(obj, stop_orders=stop_orders),
        open_order_count=sum(g.order_count for g in order_groups),
        order_groups=order_groups,
        data={"account_id": credentials["account_id"], "source": "native_perpetuals"},
    )


def _side_value(value: Any) -> int:
    text = str(value).strip().lower() if value is not None else ""
    if text in {"buy", "long", "bid", "0"}:
        return 0
    if text in {"sell", "short", "ask", "1"}:
        return 1
    raise ValueError("side must be buy/long or sell/short")


def _side_text(value: Any) -> str:
    return "buy" if _side_value(value) == 0 else "sell"


def _base_write_payload(credentials: Dict[str, str], request: Mapping[str, Any], market: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "accountId": _resolve_cap_id(credentials),
        "walletAddress": credentials["address"],
        "marketId": _market_id(market) or str(request.get("symbol") or ""),
        "sponsor": None,
        "txKind": None,
    }


def _has_position(credentials: Dict[str, str], market_id: str) -> bool:
    try:
        obj = _account_positions(credentials)
        for pos in obj.get("positions") or []:
            if str(pos.get("marketId") or "") == market_id and _decimal(pos.get("baseAssetAmount"), "0") != 0:
                return True
    except Exception:
        pass
    return False


def _order_ids_from_request(request: Mapping[str, Any]) -> List[str]:
    raw = request.get("order_ids") or request.get("orderIds") or request.get("ids") or []
    if isinstance(raw, str):
        return [x.strip() for x in raw.split(",") if x.strip()]
    return [str(x) for x in raw if str(x).strip()] if isinstance(raw, Iterable) else []


def _find_position(credentials: Dict[str, str], symbol: str, side: str = "") -> Dict[str, Any]:
    obj = _account_positions(credentials)
    wanted = symbol.strip()
    wanted_side = side.lower()
    if wanted_side == "buy":
        wanted_side = "long"
    elif wanted_side == "sell":
        wanted_side = "short"
    for pos in obj.get("positions") or []:
        if not isinstance(pos, dict):
            continue
        if wanted and wanted not in {str(pos.get("marketId") or ""), _position_symbol(pos)}:
            continue
        size = _decimal(pos.get("baseAssetAmount"), "0")
        if wanted_side and _position_side(size) != wanted_side:
            continue
        if size != 0:
            return pos
    raise ValueError("matching position not found")


def _resolve_cap_id(credentials: Dict[str, str]) -> str:
    """Resolve the Aftermath **capability object ID** for the wallet.

    ``credentials['account_id']`` carries the human account number (``"672"``)
    from ``AFTERMATH_<ALIAS>_ACCOUNT_ID``. Aftermath's CCXT build paths
    require the on-chain *capability object ID* — a 32-byte hex address — in
    the ``accountId`` field. Calling ``/api/ccxt/accounts`` with the wallet
    address returns both a ``capability`` entry and an ``account`` entry; we
    pick the capability one and cache it on the credentials dict so subsequent
    calls in the same process skip the round-trip.

    Raises ``RuntimeError`` if the capability ID is not a 32-byte hex string
    — that would mean Aftermath returned something we cannot safely send into
    an ``Address`` field.
    """
    cached = credentials.get("cap_id")
    if cached and _SUI_ADDRESS_PATTERN.match(cached):
        return cached
    body = {"address": credentials["address"]}
    response = _post_json(credentials, "/api/ccxt/accounts", body)
    if not isinstance(response, list) or not response:
        raise RuntimeError(
            f"Aftermath /api/ccxt/accounts returned an unexpected payload for "
            f"{credentials['account']!r}: {type(response).__name__}"
        )
    cap = next((row for row in response if isinstance(row, Mapping) and row.get("type") == "capability"), None)
    if not cap:
        raise RuntimeError(
            f"Aftermath /api/ccxt/accounts did not include a capability entry "
            f"for {credentials['account']!r} wallet {credentials['address']!r}"
        )
    cap_id = str(cap.get("id") or "").strip()
    if not _SUI_ADDRESS_PATTERN.match(cap_id):
        raise RuntimeError(
            f"Aftermath capability id for {credentials['account']!r} is not a "
            f"32-byte hex address: {cap_id!r}"
        )
    credentials["cap_id"] = cap_id
    return cap_id


def _is_dry_run(request: Mapping[str, Any]) -> bool:
    if "dry_run" in request:
        return bool(request.get("dry_run"))
    env = _read_env("AFTERMATH_DRY_RUN").lower()
    return env not in {"0", "false", "no", "live"}


def _dryrun_success(operation: str, credentials: Dict[str, str], result: Any, *, data: Dict[str, Any], **kwargs: Any) -> CanonicalResponse:
    payload = dict(data)
    payload["dry_run"] = True
    payload["native_response"] = result
    correlation_id = ""
    transaction_digest = ""
    if isinstance(result, Mapping):
        raw = result.get("transactionBytes") or result.get("tx_kind") or result.get("txKind") or ""
        if raw:
            try:
                correlation_id = hashlib.sha256(str(raw).encode("utf-8")).hexdigest()
            except Exception:  # noqa: BLE001
                correlation_id = ""
        digest_value = result.get("signingDigest") or result.get("digest") or result.get("txDigest")
        if digest_value is not None:
            transaction_digest = str(digest_value)
    _append_aftermath_write_log(
        {
            "operation": operation,
            "endpoint": str(payload.get("build_path") or ""),
            "correlation_id": correlation_id,
            "transaction_digest": transaction_digest,
            "execution_status": "dry_run",
            "verification_result": "not_submitted",
            "request": _sanitize_write_log_value({k: v for k, v in payload.items() if k not in {"native_response"}}),
            "response": _sanitize_write_log_value(result if isinstance(result, Mapping) else {"value": result}),
        }
    )
    return make_success(operation=operation, exchange=name, account=credentials["account"], data=payload, **kwargs)


def _live_success(operation: str, credentials: Dict[str, str], submit: Mapping[str, Any], *, data: Dict[str, Any], **kwargs: Any) -> CanonicalResponse:
    """Wrap a successful LIVE sign+submit call as a canonical response."""
    payload = dict(data)
    payload["live_submitted"] = True
    payload["dry_run"] = False
    payload["submit_path"] = submit.get("submit_path")
    submit_payload = submit.get("submit_payload") or {}
    # Redact the transaction bytes but keep signature length so callers can confirm size.
    safe_submit = {
        "submit_path": submit.get("submit_path"),
        "transactionBytes_len": len(submit_payload.get("transactionBytes") or ""),
        "signatures_count": len(submit_payload.get("signatures") or []),
        "response": submit.get("submit_response"),
    }
    payload["submit"] = safe_submit
    response_obj = submit.get("submit_response")
    if isinstance(response_obj, Mapping):
        digest = response_obj.get("digest") or response_obj.get("txDigest")
        if digest:
            payload["digest"] = digest
    return make_success(operation=operation, exchange=name, account=credentials["account"], data=payload, **kwargs)


def _live_unavailable(operation: str, credentials: Dict[str, str], message: str = "Aftermath native LIVE signing/submission is not enabled in this runtime.") -> CanonicalResponse:
    return make_failure(operation=operation, exchange=name, account=credentials["account"], code="LIVE_SIGNING_UNAVAILABLE", message=message)


# Aftermath's API does not expose any non-CCXT write surface. The build/submit
# pair ``/api/ccxt/build/{createOrders,cancelOrders,setLeverage,...}`` and
# ``/api/ccxt/submit/{createOrders,cancelOrders,setLeverage,...}`` is the only
# way to construct and submit perpetuals transactions. We deliberately do NOT
# import the Python ``ccxt`` package — the agent talks to Aftermath's REST
# surface directly. The agent docstring's "no CCXT" claim therefore means:
# "no Python ccxt import; reads use native /api/perpetuals/* and writes use
# Aftermath's documented /api/ccxt/build/* and /api/ccxt/submit/* endpoints."
_BUILD_ROUTES: Dict[str, str] = {
    "createOrders": "/api/ccxt/build/createOrders",
    "cancelOrders": "/api/ccxt/build/cancelOrders",
    "setLeverage": "/api/ccxt/build/setLeverage",
}
# Aftermath's stop-order index lags the consensus commit by a short while, so
# the first read after a successful native cancel can still show the ticket.
# Retry the authoritative verification a few times before declaring failure.
_REMOVAL_VERIFY_ATTEMPTS = 4
_REMOVAL_VERIFY_DELAY_SECONDS = 1.5
_SUBMIT_ROUTES: Dict[str, str] = {
    "createOrders": "/api/ccxt/submit/createOrders",
    "cancelOrders": "/api/ccxt/submit/cancelOrders",
    "setLeverage": "/api/ccxt/submit/setLeverage",
}

# Aftermath's /api/ccxt/build/createOrders rejects large `orders[]` arrays with
# HTTP 500 (PTB size / computation limit on Sui). We therefore cap each
# createOrders PTB at this many child orders and submit multiple PTBs when N>cap.
AFTERMATH_MAX_ORDERS_PER_PTB: int = 20
AFTERMATH_LADDER_DEFAULT_BATCH_SIZE: int = 10
AFTERMATH_LADDER_DEFAULT_BATCH_PAUSE_SECONDS: float = 5.0
AFTERMATH_LADDER_VERIFY_ATTEMPTS: int = 4
AFTERMATH_LADDER_VERIFY_DELAY_SECONDS: float = 1.5
AFTERMATH_LADDER_RETRY_BACKOFF_SECONDS: Tuple[float, float, float] = (15.0, 30.0, 60.0)


def _ladder_submission_mode() -> str:
    raw = _read_env("AFTERMATH_LADDER_SUBMISSION_MODE").strip().lower()
    if raw in {"batch", "sequential"}:
        return raw
    return "batch"


def _ladder_batch_size() -> int:
    raw = _read_env("AFTERMATH_LADDER_BATCH_SIZE")
    if not raw:
        value = AFTERMATH_LADDER_DEFAULT_BATCH_SIZE
    else:
        try:
            value = int(raw)
        except ValueError:
            value = AFTERMATH_LADDER_DEFAULT_BATCH_SIZE
    cap = AFTERMATH_MAX_ORDERS_PER_PTB
    if submission_transport() == "sui_direct":
        cap = min(cap, AFTERMATH_SUI_DIRECT_MAX_ORDERS_PER_PTB)
    return max(1, min(value, cap))


def _ladder_batch_pause_seconds() -> float:
    raw = _read_env("AFTERMATH_LADDER_BATCH_PAUSE_SECONDS")
    if not raw:
        return max(0.0, float(AFTERMATH_LADDER_DEFAULT_BATCH_PAUSE_SECONDS))
    try:
        return max(0.0, float(raw))
    except ValueError:
        return max(0.0, float(AFTERMATH_LADDER_DEFAULT_BATCH_PAUSE_SECONDS))


def _ladder_id(operation: Mapping[str, Any], credentials: Mapping[str, str], count: int) -> str:
    execution_id = str(operation.get("execution_id") or "").strip()
    if not execution_id:
        execution_id = uuid.uuid4().hex
    return execution_id


def _ladder_client_order_id(ladder_id: str, child_index: int, used_ids: Optional[set[str]] = None) -> str:
    used = used_ids if used_ids is not None else set()
    for probe in range(1024):
        seed = f"{ladder_id}|{child_index}|{probe}".encode("utf-8")
        digest = hashlib.sha256(seed).digest()[:8]
        candidate = str(int.from_bytes(digest, "big", signed=False))
        if candidate not in used:
            used.add(candidate)
            return candidate
    raise RuntimeError("clientOrderId collision while deriving Aftermath ladder child id")


def _valid_ladder_client_order_id(value: Any) -> bool:
    text = str(value or "")
    return bool(re.fullmatch(r"(?:0|[1-9][0-9]*)", text)) and int(text) <= 2**64 - 1


def _stamp_ladder_child_client_order_ids(
    ladder_id: str,
    child_states: Sequence[Dict[str, Any]],
    orders: Sequence[Dict[str, Any]],
    expected_children: Sequence[Dict[str, Any]],
    used_ids: set[str],
) -> List[str]:
    """Assign durable u64 decimal clientOrderIds before any child is submitted.

    Resume reuses already-persisted IDs. A new execution_id yields a new set.
    Aftermath clientOrderId is a caller tag, not exchange-level idempotency.
    """
    assigned: List[str] = []
    seen: set[str] = set()
    for idx, child in enumerate(child_states):
        existing = str(child.get("client_order_id") or "").strip()
        if existing and existing not in seen:
            cid = existing
        else:
            # Regenerate duplicates and refuse malformed restored IDs before
            # they can become ambiguous identifiers in a recovery attempt.
            if existing and not _valid_ladder_client_order_id(existing):
                raise ValueError(f"invalid persisted Aftermath clientOrderId at child {idx}")
            cid = _ladder_client_order_id(ladder_id, idx, used_ids | seen)
            child["client_order_id"] = cid
        if not _valid_ladder_client_order_id(cid):
            raise ValueError(f"invalid Aftermath clientOrderId at child {idx}")
        used_ids.add(cid)
        seen.add(cid)
        assigned.append(cid)
        if idx < len(orders):
            orders[idx]["clientOrderId"] = cid
        if idx < len(expected_children):
            expected_children[idx]["index"] = idx
            if expected_children[idx].get("amount") is None:
                expected_children[idx]["amount"] = expected_children[idx].get("size")
            expected_children[idx]["clientOrderId"] = cid
            expected_children[idx]["client_order_id"] = cid
    return assigned


def _aftermath_pre_execution_gas_rejection(error_text: str) -> bool:
    text = (error_text or "").lower()
    return any(token in text for token in AFTERMATH_PRE_EXECUTION_GAS_TOKENS)


def _aftermath_ladder_failure_stage(error_text: str) -> str:
    text = (error_text or "").lower()
    if _aftermath_pre_execution_gas_rejection(text):
        return "gas"
    if "/api/ccxt/build/" in text or "invalid clientorderid" in text or "error 2026" in text:
        return "build"
    return "submit"


def _aftermath_ladder_definitive_pre_exec_failure(stage: str) -> bool:
    return str(stage or "") in {"build", "gas"}


def _aftermath_ladder_retryable_submit_error(error_text: str) -> bool:
    text = (error_text or "").lower()
    return any(
        token in text
        for token in (
            "http 429",
            "http 502",
            "http 503",
            "http 504",
            "origin_bad_gateway",
            "bad gateway",
            "gateway timeout",
            "timeout",
            "timed out",
            "connection reset",
            "connection aborted",
            "temporarily unavailable",
            "service unavailable",
            "read timeout",
            "network is unreachable",
        )
    )


def _aftermath_retry_backoff_seconds(error_text: str, attempt: int) -> float:
    match = re.search(r"retry-after[:\s]+(\d+(?:\.\d+)?)", error_text or "", flags=re.I)
    if match:
        try:
            return max(0.0, float(match.group(1)))
        except ValueError:
            pass
    idx = min(max(int(attempt), 0), len(AFTERMATH_LADDER_RETRY_BACKOFF_SECONDS) - 1)
    return float(AFTERMATH_LADDER_RETRY_BACKOFF_SECONDS[idx])


def _market_max_pending_orders(params: Mapping[str, Any]) -> Optional[int]:
    """Read the per-market resting-order cap from ``marketParams``.

    ``maxPendingOrders`` is the number of pending (resting) orders one account
    may hold on a market. Returns ``None`` when the cap is absent or
    unparseable so callers fail safe instead of assuming unlimited capacity.
    """
    if not isinstance(params, Mapping):
        return None
    raw = params.get("maxPendingOrders")
    if raw is None:
        return None
    text = str(raw).strip().rstrip("n")
    if not re.fullmatch(r"\d+", text):
        return None
    value = int(text)
    return value if value >= 0 else None


def _ladder_open_order_count(credentials: Dict[str, str], ch_id: str) -> Optional[int]:
    """Count existing open orders (BUY and SELL) for one market/account.

    Returns ``None`` when the authoritative read cannot be completed so the
    preflight can fail safe rather than treat the count as zero.
    """
    try:
        return len(_open_orders_for(credentials, ch_id))
    except Exception:  # noqa: BLE001
        logger.warning("Aftermath open-order count read failed", exc_info=True)
        return None


def _ladder_capacity_info(credentials: Dict[str, str], market: Mapping[str, Any]) -> Dict[str, Any]:
    """Compute pending-order capacity for the selected market/account."""
    ch_id = _ch_id(market) or _market_id(market)
    max_pending = _market_max_pending_orders(_market_params(market))
    existing = _ladder_open_order_count(credentials, ch_id)
    verified = max_pending is not None and existing is not None
    available = (max(0, max_pending - existing)) if verified else None
    return {
        "symbol": _market_symbol(market) or "",
        "ch_id": ch_id,
        "max_pending_orders": max_pending,
        "existing_pending_orders": existing,
        "available_slots": available,
        "verified_capacity": verified,
    }


def _ladder_capacity_operation(credentials: Dict[str, str], request: Mapping[str, Any]) -> CanonicalResponse:
    """Read-only capacity report for the wizard's order-count step."""
    symbol = str(request.get("symbol") or "").strip()
    if not symbol:
        return make_failure(operation="ladder_capacity", exchange=name,
                            account=credentials.get("account", ""),
                            code="LADDER_CAPACITY_UNKNOWN",
                            message="A symbol is required to query ladder capacity.")
    try:
        market = _find_market(credentials, symbol)
    except Exception as exc:  # noqa: BLE001
        return make_failure(operation="ladder_capacity", exchange=name,
                            account=credentials.get("account", ""),
                            code="LADDER_CAPACITY_UNKNOWN",
                            message=_redact_credentials(str(exc), credentials))
    info = _ladder_capacity_info(credentials, market)
    return make_success(operation="ladder_capacity", exchange=name,
                        account=credentials.get("account", ""), data=info)


def _validate_ladder_pending_capacity(
    credentials: Dict[str, str],
    market: Mapping[str, Any],
    count: int,
    *,
    existing_pending: Optional[int] = None,
) -> Optional[CanonicalResponse]:
    """Fail-safe pending-order capacity preflight for a ladder.

    Returns a failure response when (a) the market cap cannot be read, (b) the
    current open-order count cannot be read, or (c) the requested children plus
    existing open orders exceed the per-market cap. Returns ``None`` when the
    ladder fits. Never truncates, redistributes, or silently resizes.
    """
    ch_id = _ch_id(market) or _market_id(market)
    max_pending = _market_max_pending_orders(_market_params(market))
    if max_pending is None:
        return make_failure(
            operation="ladder", exchange=name,
            account=credentials.get("account", ""),
            code="LADDER_CAPACITY_UNKNOWN",
            message=(
                "Cannot verify Aftermath's maximum pending-order limit for this "
                "market, so the ladder is being refused rather than risking an "
                "on-chain rejection."
            ),
        )
    existing = existing_pending if existing_pending is not None else _ladder_open_order_count(credentials, ch_id)
    if existing is None:
        return make_failure(
            operation="ladder", exchange=name,
            account=credentials.get("account", ""),
            code="LADDER_CAPACITY_UNKNOWN",
            message=(
                "Cannot read the current open orders for this market, so the "
                "ladder is being refused rather than assuming unlimited capacity."
            ),
        )
    wanted = int(count)
    if wanted <= 0:
        return None
    if existing + wanted > max_pending:
        available = max(0, max_pending - existing)
        return make_failure(
            operation="ladder", exchange=name,
            account=credentials.get("account", ""),
            code="LADDER_OVER_MAX_PENDING_ORDERS",
            message=(
                f"A ladder of {wanted} orders would exceed Aftermath's "
                f"{max_pending}-order limit for this market "
                f"({existing} already open, {available} slots available). "
                "Reduce the order count; the ladder will not be truncated or redistributed."
            ),
        )
    return None


def _build_ladder_batch_plan(
    child_indices: Sequence[int],
    submission_mode: str,
    batch_size: int,
    child_prices_q: Sequence[Decimal],
    child_sizes_q: Sequence[Decimal],
) -> List[Dict[str, Any]]:
    """Build a batch plan over a (possibly resume-filtered) set of child indices.

    Preserves the caller's original child indices so prices, sizes and
    clientOrderIds are re-read from the original child lists rather than
    regenerated or redistributed.
    """
    indices = list(child_indices)
    if submission_mode == "sequential":
        return [
            {
                "batch": batch_no,
                "start_index": idx,
                "end_index": idx,
                "child_indices": [idx],
                "notional_usd": str(child_prices_q[idx] * child_sizes_q[idx]),
            }
            for batch_no, idx in enumerate(indices, start=1)
        ]
    plan: List[Dict[str, Any]] = []
    for batch_no, start in enumerate(range(0, len(indices), batch_size), start=1):
        idxs = indices[start : start + batch_size]
        plan.append({
            "batch": batch_no,
            "start_index": idxs[0],
            "end_index": idxs[-1],
            "child_indices": list(idxs),
            "notional_usd": str(sum(child_prices_q[i] * child_sizes_q[i] for i in idxs)),
        })
    return plan


def _aftermath_ladder_emit_progress(callback: Any, **payload: Any) -> None:
    if not callable(callback):
        return
    try:
        callback(dict(payload))
    except Exception:  # noqa: BLE001
        logger.debug("Aftermath ladder progress callback failed", exc_info=True)


def _aftermath_ladder_load_journal(execution_id: str) -> List[Dict[str, Any]]:
    execution_id = str(execution_id or "").strip()
    if not execution_id:
        return []
    records: List[Dict[str, Any]] = []
    try:
        with _AFTERMATH_WRITE_LOG_PATH.open("r", encoding="utf-8") as handle:
            for line in handle:
                if execution_id not in line:
                    continue
                try:
                    record = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(record, dict):
                    continue
                if str(record.get("ladder_id") or record.get("execution_id") or "").strip() != execution_id:
                    continue
                if record.get("operation") != "ladder_journal":
                    continue
                records.append(record)
    except FileNotFoundError:
        return []
    except Exception:  # noqa: BLE001
        logger.debug("Aftermath ladder journal load failed", exc_info=True)
        return []
    records.sort(key=lambda item: str(item.get("utc_timestamp") or ""))
    return records


def _build_metadata(credentials: Dict[str, str], *, gas_from_address_balance: bool = True) -> Dict[str, Any]:
    """Build a ``TransactionMetadata`` payload — only ``sender`` is required by
    Aftermath. We request gas from the sender's SUI address balance so the
    agent wallet's 0.1 SUI covers the cost (avoids race conditions with
    concurrent gas-coin selections).
    """
    meta: Dict[str, Any] = {"sender": credentials["address"]}
    if gas_from_address_balance:
        meta["gasFromAddressBalance"] = True
    return meta


def _ch_id(market: Mapping[str, Any]) -> str:
    """Return the clearing-house ID for a market row.

    Aftermath's build paths take ``chId`` (clearing-house object ID), not the
    market's own object ID. The ``/ccxt/markets`` response publishes ``chId``
    on each ``Market``. The native ``/api/perpetuals/markets`` rows we cache
    carry only ``objectId`` — and on Aftermath's perpetuals architecture, the
    market object IS the clearing house, so ``objectId`` is a valid ``chId``.
    """
    return str(
        market.get("chId")
        or market.get("clearingHouseId")
        or market.get("id")
        or market.get("objectId")
        or market.get("marketId")
        or ""
    ).strip()


def _native_price_float(value: Any) -> Optional[float]:
    """Convert a human-readable price (e.g. ``"120.5"``) to the float Aftermath's
    CCXT build paths accept. The native ``place-limit-order`` paths used scaled
    integers; the CCXT build path uses plain floats.
    """
    if value is None or value == "":
        return None
    return float(value)


def _native_amount_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    return float(value)


def _looks_like_sui_transaction_digest(value: str) -> bool:
    text = str(value or "").strip()
    if not text or text.isdigit():
        return False
    if len(text) < 20 or len(text) > 64:
        return False
    return all(ch in "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz" for ch in text)


def _query_sui_transaction(digest: str) -> Dict[str, Any]:
    """Look up a transaction by canonical digest. Empty dict means not found / unknown."""
    digest = str(digest or "").strip()
    if not digest:
        return {}
    query = """
    query($d: String!) {
      transaction(digest: $d) {
        digest
        effects {
          status
          digest
          executionError { message }
          events(first: 50) {
            nodes {
              sequenceNumber
              contents { json type { repr } }
            }
          }
        }
      }
    }
    """
    try:
        body = _sui_graphql(query, {"d": digest})
    except Exception as exc:  # noqa: BLE001
        logger.debug("Sui transaction lookup failed: %s", type(exc).__name__)
        return {"lookup_error": type(exc).__name__}
    data = body.get("data") if isinstance(body, Mapping) else None
    if not isinstance(data, Mapping):
        return {}
    row = data.get("transaction")
    return dict(row) if isinstance(row, Mapping) else {}


def _effects_execution_status(tx: Mapping[str, Any]) -> str:
    effects = tx.get("effects") if isinstance(tx, Mapping) else None
    if not isinstance(effects, Mapping):
        return "UNKNOWN"
    status = effects.get("status")
    if isinstance(status, Mapping):
        if status.get("success") is True:
            return "SUCCESS"
        if status.get("success") is False or status.get("failure") or status.get("error"):
            return "FAILURE"
        inner = str(status.get("status") or "").upper()
        if inner == "SUCCESS":
            return "SUCCESS"
        if inner in {"FAILURE", "FAILED"}:
            return "FAILURE"
        return "UNKNOWN"
    text = str(status or "").upper()
    if text == "SUCCESS":
        return "SUCCESS"
    if text in {"FAILURE", "FAILED"}:
        return "FAILURE"
    return "UNKNOWN"


def _effects_event_nodes(tx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    effects = tx.get("effects") if isinstance(tx, Mapping) else None
    if not isinstance(effects, Mapping):
        return []
    events = effects.get("events")
    if isinstance(events, Mapping):
        nodes = events.get("nodes") or events.get("edges") or []
        out: List[Dict[str, Any]] = []
        for node in nodes:
            if isinstance(node, Mapping) and isinstance(node.get("node"), Mapping):
                out.append(dict(node["node"]))
            elif isinstance(node, Mapping):
                out.append(dict(node))
        return out
    if isinstance(events, list):
        return [dict(e) for e in events if isinstance(e, Mapping)]
    return []


def _sign_and_submit(
    credentials: Dict[str, str],
    route_name: str,
    build_payload: Mapping[str, Any],
    *,
    persist_meta: Optional[Mapping[str, Any]] = None,
    allow_execute: bool = True,
    progress_callback: Any = None,
) -> Dict[str, Any]:
    """Build via Aftermath, sign locally, persist, then submit on the selected transport.

    ``allow_execute=False`` stops after persist (nonbroadcast). Live execution of
    ``sui_direct`` still requires AFTERMATH_SUBMISSION_TRANSPORT=sui_direct.
    """
    build_path = _BUILD_ROUTES[route_name]
    submit_path = _SUBMIT_ROUTES[route_name]
    honor_retry_after(submit_path)
    _aftermath_ladder_emit_progress(progress_callback, status="building")
    build_response = _post_json(credentials, build_path, dict(build_payload))
    if not isinstance(build_response, Mapping):
        raise RuntimeError(f"Aftermath {build_path} returned a non-object response")
    tx_bytes_b64 = str(build_response.get("transactionBytes") or "").strip()
    signing_digest_b64 = str(build_response.get("signingDigest") or "").strip()
    if not tx_bytes_b64 or not signing_digest_b64:
        raise RuntimeError(
            f"Aftermath {build_path} did not include transactionBytes/signingDigest"
        )
    try:
        signing_digest = b64decode(signing_digest_b64, validate=False)
        tx_bytes = b64decode(tx_bytes_b64, validate=False)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Aftermath signingDigest/transactionBytes were not valid base64: {type(exc).__name__}") from exc
    local_signing = sui_intent_signing_digest(tx_bytes)
    if signing_digest != local_signing:
        logger.debug("Aftermath signingDigest differed from local Sui intent digest of transactionBytes")
    transaction_digest = sui_transaction_digest_b58(tx_bytes)
    signing_digest_text = signing_digest_b58(tx_bytes)
    sender = str((build_payload.get("metadata") or {}).get("sender") or credentials.get("address") or "")
    if sender and credentials.get("address") and sender.lower() != str(credentials.get("address")).lower():
        raise RuntimeError("Aftermath build sender does not match the configured agent address")
    sponsor_sig = build_response.get("sponsorSignature")
    _aftermath_ladder_emit_progress(progress_callback, status="signing")
    try:
        signer = SuiSigner(credentials["private_key"])
    except SuiSigningError as exc:
        raise RuntimeError(f"failed to initialize Sui signer: {exc}") from exc
    sender_signature = signer.serialized_user_signature(signing_digest)
    signatures: List[str] = (
        [str(sponsor_sig), sender_signature] if sponsor_sig else [sender_signature]
    )
    transport = submission_transport()
    if transport == "sui_direct" and allow_execute:
        required = _parse_tx_gas_budget_mist(tx_bytes, sender) or AFTERMATH_SUI_DIRECT_GAS_BUDGET_MIST_PER_10
        _ensure_sui_address_balance_covers_gas(sender, required)
    artifact = {
        "execution_id": str((persist_meta or {}).get("execution_id") or ""),
        "child_indices": list((persist_meta or {}).get("child_indices") or []),
        "client_order_ids": list((persist_meta or {}).get("client_order_ids") or []),
        "route_name": route_name,
        "transport": transport,
        "sender": sender,
        "gas_owner": sender,
        "transaction_digest": transaction_digest,
        "signing_digest": signing_digest_text,
        "transaction_bytes": tx_bytes_b64,
        "signatures": signatures,
        "sponsor_signature": str(sponsor_sig) if sponsor_sig else "",
    }
    persist_path = None
    public = artifact_public_fields(artifact)
    if persist_meta is not None or transport == "sui_direct":
        persist_path = persist_signed_transaction(artifact)
        public["persist_name"] = persist_path.name
    if not allow_execute:
        return {
            "build_path": build_path,
            "submit_path": submit_path,
            "submit_payload": {"transactionBytes": "[REDACTED]", "signatures": []},
            "submit_response": {"dry_run": True, "transaction_digest": transaction_digest, "signing_digest": signing_digest_text},
            "transaction_digest": transaction_digest,
            "signing_digest": signing_digest_text,
            "transport": transport,
            "artifact": public,
            "executed": False,
        }
    submit_payload = {
        "transactionBytes": tx_bytes_b64,
        "signatures": signatures,
    }
    if transport == "sui_direct":
        _aftermath_ladder_emit_progress(progress_callback, status="submitting")
        result = _execute_sui_transaction(tx_bytes, signatures)
        effects = ((result.get("executeTransaction") or {}) if isinstance(result, Mapping) else {}).get("effects") or {}
        submit_response = {
            "transaction_digest": transaction_digest,
            "signing_digest": signing_digest_text,
            "effects_status": effects.get("status"),
            "effects_digest": effects.get("digest"),
            "digest": transaction_digest,
            "txDigest": transaction_digest,
        }
        return {
            "build_path": build_path,
            "submit_path": "sui_graphql_executeTransaction",
            "submit_payload": {"transactionBytes": "[REDACTED]", "signatures_count": len(signatures)},
            "submit_response": submit_response,
            "transaction_digest": transaction_digest,
            "signing_digest": signing_digest_text,
            "transport": transport,
            "artifact": public,
            "executed": True,
        }
    _aftermath_ladder_emit_progress(progress_callback, status="submitting")
    submit_response = _post_json(credentials, submit_path, submit_payload)
    safe_response = dict(submit_response) if isinstance(submit_response, Mapping) else {"value": submit_response}
    # Never treat an Aftermath order id as a Sui digest.
    raw_digest = str(safe_response.get("digest") or safe_response.get("txDigest") or "")
    if not _looks_like_sui_transaction_digest(raw_digest):
        safe_response["exchange_order_id"] = raw_digest
        safe_response["digest"] = transaction_digest
        safe_response["txDigest"] = transaction_digest
    else:
        safe_response["digest"] = raw_digest
        safe_response["txDigest"] = raw_digest
    safe_response["transaction_digest"] = transaction_digest
    safe_response["signing_digest"] = signing_digest_text
    return {
        "build_path": build_path,
        "submit_path": submit_path,
        "submit_payload": submit_payload,
        "submit_response": safe_response,
        "transaction_digest": transaction_digest,
        "signing_digest": signing_digest_text,
        "transport": transport,
        "artifact": public,
        "executed": True,
    }


def _new_order(credentials: Dict[str, str], request: Mapping[str, Any]) -> CanonicalResponse:
    symbol = str(request.get("symbol") or "").strip()
    market = _find_market(credentials, symbol)
    ch_id = _ch_id(market) or _market_id(market) or symbol
    side = _side_text(request.get("side"))  # CCXT takes strings, not ints
    order_type = str(request.get("order_type") or request.get("type") or "limit").strip().lower()
    if order_type not in {"market", "limit"}:
        raise ValueError("order_type must be 'market' or 'limit'")
    volume = request.get("volume") or request.get("size") or request.get("amount")
    if volume is None:
        raise ValueError("Missing volume")
    display_symbol = _market_symbol(market)
    order: Dict[str, Any] = {
        "chId": ch_id,
        "type": order_type,
        "side": side,
        "amount": _native_amount_float(volume),
        "reduceOnly": bool(request.get("reduce_only", False)),
    }
    if order_type == "limit":
        price = request.get("price")
        if price is None:
            raise ValueError("Missing price for limit order")
        order["price"] = _native_price_float(price)
    if request.get("client_order_id"):
        order["clientOrderId"] = str(request["client_order_id"])
    build_payload: Dict[str, Any] = {
        "accountId": _resolve_cap_id(credentials),
        "deallocateFreeCollateral": False,
        "metadata": _build_metadata(credentials),
        "orders": [order],
    }
    if _is_dry_run(request):
        build_response = _post_json(credentials, _BUILD_ROUTES["createOrders"], build_payload)
        result = CanonicalOrderResult(
            symbol=display_symbol,
            side=side,
            order_type=order_type,
            requested_volume=str(volume),
            requested_price=str(request.get("price") or "market"),
            submitted_volume="0",
            submitted_price=str(request.get("price") or "market"),
            verified=False,
            status="dry_run",
        )
        native = build_response if isinstance(build_response, Mapping) else {}
        tx_b64 = str(native.get("transactionBytes") or "")
        signing_b64 = str(native.get("signingDigest") or "")
        tx_digest = ""
        sign_digest = ""
        if tx_b64:
            try:
                tx_bytes = b64decode(tx_b64, validate=False)
                tx_digest = sui_transaction_digest_b58(tx_bytes)
                sign_digest = signing_digest_b58(tx_bytes)
            except Exception:  # noqa: BLE001
                tx_digest = ""
        return _dryrun_success(
            "new_order",
            credentials,
            build_response,
            data={
                "build_path": _BUILD_ROUTES["createOrders"],
                "payload": _safe_payload(build_payload),
                "dry_run_note": "Aftermath transaction was built only; it was not signed or submitted.",
                "transaction_digest": tx_digest,
                "signing_digest": sign_digest,
                "exchange_order_id": None,
            },
            order=result,
        )
    persist_meta = request.get("persist_meta") if isinstance(request.get("persist_meta"), Mapping) else None
    submit = _sign_and_submit(
        credentials,
        "createOrders",
        build_payload,
        persist_meta=persist_meta,
        progress_callback=(lambda payload: _aftermath_ladder_emit_progress(request.get("on_progress"), **payload))
        if callable(request.get("on_progress")) else None,
    )
    submit_resp = submit.get("submit_response") if isinstance(submit.get("submit_response"), Mapping) else {}
    tx_digest = str(submit.get("transaction_digest") or "")
    result = CanonicalOrderResult(
        symbol=display_symbol,
        side=side,
        order_type=order_type,
        requested_volume=str(volume),
        requested_price=str(request.get("price") or "market"),
        submitted_volume=str(volume),
        submitted_price=str(request.get("price") or "market"),
        verified=True,
        status="submitted",
        exchange_order_id=str(submit_resp.get("exchange_order_id") or "") or None,
    )
    return _live_success(
        "new_order",
        credentials,
        submit,
        data={
            "build_path": _BUILD_ROUTES["createOrders"],
            "payload": _safe_payload(build_payload),
            "operation": "new_order",
            "transaction_digest": tx_digest,
            "signing_digest": str(submit.get("signing_digest") or ""),
            "exchange_order_id": submit_resp.get("exchange_order_id"),
            "transport": submit.get("transport"),
        },
        order=result,
    )


def _ladder_distribution_weights(order_count: int, distribution: str) -> List[Decimal]:
    """Return per-child size weights for a ladder.

    Matches the wizard preview exactly: ``uniform`` → equal weights;
    ``half_gaussian`` → ``exp(-((3 * (count-1-i) / (count-1))²) / 2)`` which is
    smallest near ``start`` (i=0) and largest near ``end`` (i=count-1).
    Same canonical math used by the Hyperliquid agent so the preview and the
    live submission stay in sync.
    """
    if order_count <= 0:
        return []
    distribution_key = str(distribution or "").strip().lower()
    if distribution_key == "uniform":
        return [Decimal("1")] * order_count
    if distribution_key != "half_gaussian":
        raise ValueError("UNSUPPORTED_DISTRIBUTION")
    if order_count == 1:
        return [Decimal("1")]
    weights: List[Decimal] = []
    span = Decimal(order_count - 1)
    for index in range(order_count):
        z = Decimal("3") * (span - Decimal(index)) / span
        weight = math.exp(-(float(z) ** 2) / 2.0)
        weights.append(Decimal(str(weight)))
    return weights


def _match_ladder_children(
    live: Sequence[Mapping[str, Any]],
    expected_children: Sequence[Mapping[str, Any]],
    *,
    exclude_order_ids: Optional[Sequence[str] | set[str]] = None,
) -> Tuple[int, List[Dict[str, Any]], List[Mapping[str, Any]]]:
    """Match expected ladder children against *newly created* live orders.

    Pre-existing exchange order IDs in ``exclude_order_ids`` cannot confirm a
    newly submitted child, even when price/side/quantity coincide.
    """
    if not expected_children:
        return 0, [], []
    excluded = {str(x) for x in (exclude_order_ids or []) if str(x).strip()}
    candidates = filter_new_live_orders(live, excluded) if excluded else list(live)
    matched: List[Dict[str, Any]] = []
    remaining: List[Mapping[str, Any]] = []
    used: set[int] = set()
    for child in expected_children:
        c_price = _decimal(child.get("price"), "0")
        c_side = str(child.get("side") or "").lower()
        c_size = abs(_decimal(child.get("amount"), "0"))
        wanted_client = str(child.get("clientOrderId") or child.get("client_order_id") or "").strip()
        matched_row: Optional[Dict[str, Any]] = None
        for idx, order in enumerate(candidates):
            if idx in used:
                continue
            oid = str(order.get("id") or order.get("orderId") or "").strip()
            if oid and oid in excluded:
                continue
            o_client = str(order.get("clientOrderId") or order.get("client_order_id") or "").strip()
            if wanted_client and o_client and o_client != wanted_client:
                continue
            o_side = str(order.get("side") or "").lower()
            if o_side != c_side:
                continue
            o_price = _decimal(order.get("price"), "0")
            o_size = abs(_decimal(order.get("remaining") or order.get("amount") or "0"))
            if o_price == 0 or c_price == 0:
                continue
            if abs(o_price - c_price) / c_price > Decimal("0.000001"):
                continue
            if c_size > 0 and o_size > 0 and abs(o_size - c_size) / c_size > Decimal("0.01"):
                continue
            used.add(idx)
            matched_row = {
                "order_id": oid,
                "price": str(o_price),
                "size": str(o_size),
                "side": o_side,
                "client_order_id": o_client,
                "preexisting": False,
            }
            matched.append(matched_row)
            break
        if matched_row is None:
            remaining.append(child)
    return len(matched), matched, remaining


def _verify_ladder_children(
    credentials: Dict[str, str],
    ch_id: str,
    expected_children: Sequence[Mapping[str, Any]],
    *,
    attempts: int = AFTERMATH_LADDER_VERIFY_ATTEMPTS,
    delay_seconds: float = AFTERMATH_LADDER_VERIFY_DELAY_SECONDS,
    exclude_order_ids: Optional[Sequence[str] | set[str]] = None,
    transaction_digest: Optional[str] = None,
) -> Tuple[int, List[Dict[str, Any]], int, List[Mapping[str, Any]]]:
    """Confirm children from transaction effects, then supplementary open orders."""
    if not expected_children:
        return 0, [], 0, []
    excluded = list(exclude_order_ids or [])
    digest = str(transaction_digest or "").strip()
    account_id = str(credentials.get("account_id") or "")

    if digest and _looks_like_sui_transaction_digest(digest):
        tx = _query_sui_transaction(digest)
        last_status = _effects_execution_status(tx)
        if last_status == "FAILURE":
            return 0, [], 1, list(expected_children)
        if last_status == "SUCCESS":
            mapped = map_events_to_children(
                _effects_event_nodes(tx),
                expected_children,
                account_id=account_id,
                market_id=ch_id,
            )
            mapped_rows = []
            leftover = []
            for child, row in zip(expected_children, mapped.get("children") or []):
                if row.get("state") in {"resting", "filled", "partial"}:
                    mapped_rows.append({
                        "order_id": row.get("order_id") or "",
                        "price": str(child.get("price") or ""),
                        "size": str(child.get("amount") or child.get("size") or ""),
                        "side": str(child.get("side") or ""),
                        "client_order_id": row.get("client_order_id") or "",
                        "effects_state": row.get("state"),
                        "preexisting": False,
                    })
                else:
                    leftover.append(child)
            if not leftover:
                return len(mapped_rows), mapped_rows, 1, []
            extra_count, extra_rows, extra_attempts, still = _verify_ladder_children(
                credentials,
                ch_id,
                leftover,
                attempts=attempts,
                delay_seconds=delay_seconds,
                exclude_order_ids=excluded,
                transaction_digest=None,
            )
            return len(mapped_rows) + extra_count, mapped_rows + extra_rows, extra_attempts, list(still)
        # UNKNOWN / delayed indexing: supplementary open-order poll below.

    if not ch_id:
        return 0, [], 0, list(expected_children)

    def _read() -> List[Dict[str, Any]]:
        return _open_orders_for(credentials, ch_id)

    def _remaining(live: Any) -> List[Mapping[str, Any]]:
        _, _, remaining = _match_ladder_children(
            live if isinstance(live, Sequence) else [],
            expected_children,
            exclude_order_ids=excluded,
        )
        return list(remaining)

    verify_attempts, live, remaining = _poll_authoritative_state(
        _read,
        _remaining,
        attempts=attempts,
        delay_seconds=delay_seconds,
    )
    matched_count, matched_rows, remaining = _match_ladder_children(
        live if isinstance(live, Sequence) else [],
        expected_children,
        exclude_order_ids=excluded,
    )
    return matched_count, matched_rows, verify_attempts, list(remaining)


# Aftermath enforces a per-order minimum notional (usd) per market. The
# documented field is ``marketParams.minOrderUsdValue`` on
# ``/api/perpetuals/all-markets``. The value defaults to 1.0 USD for every
# market we have observed, but we read it from marketParams at runtime and
# fall back to 1.0 if the field is absent. ``_validate_children_min_notional``
# is the single source of truth for the per-child check — there is no
# Aftermath-documented per-PTB cap, so we do not enforce one client-side.


def _validate_children_min_notional(
    child_orders: Sequence[Mapping[str, Any]],
    min_order_usd_value: Decimal,
) -> Optional[CanonicalResponse]:
    """Return a clear error response when any child violates Aftermath's
    per-order minimum notional, else ``None``. The exact offending child
    (index, side, price, size, notional) is reported so the wizard can
    surface it instead of opaque HTTP 500.
    """
    for idx, child in enumerate(child_orders):
        price = _decimal(child.get("price"), "0")
        amount = abs(_decimal(child.get("amount"), "0"))
        if price <= 0 or amount <= 0:
            continue
        notional = price * amount
        if notional < min_order_usd_value:
            return make_failure(
                operation="ladder", exchange=name, account="",
                code="CHILD_BELOW_MIN_NOTIONAL",
                message=(
                    f"child #{idx} {child.get('side','?')} notional "
                    f"${notional:.4f} (price ${price:.4f} × size {amount}) "
                    f"is below Aftermath's per-order minimum "
                    f"${min_order_usd_value:.2f}. "
                    f"Increase total_volume or reduce order_count."
                ),
            )
    return None


def _max_order_size(
    credentials: Dict[str, str],
    ch_id: str,
    side: int,
    price: Decimal,
    scaling_factor: Decimal,
) -> Optional[Decimal]:
    """Call Aftermath's documented ``/api/perpetuals/account/max-order-size``
    endpoint. Returns the largest base-asset size this account can place at
    the given side/price right now, or ``None`` if the request fails.
    """
    payload: Dict[str, Any] = {
        "accountId": credentials.get("account_id"),
        "marketId": ch_id,
        "side": int(side),
        "price": float(price),
    }
    try:
        resp = _post_json(credentials, "/api/perpetuals/account/max-order-size", payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Aftermath max-order-size probe failed: %s", _redact_credentials(str(exc), credentials))
        return None
    raw = resp.get("maxOrderSize") if isinstance(resp, Mapping) else None
    if raw is None:
        return None
    text = str(raw).rstrip("n")
    try:
        scaled = Decimal(text)
    except Exception:  # noqa: BLE001
        return None
    return scaled * scaling_factor


def _validate_ladder_capacity(
    credentials: Dict[str, str],
    ch_id: str,
    side_text: str,
    child_prices: Sequence[Decimal],
    child_sizes: Sequence[Decimal],
    scaling_factor: Decimal,
) -> Optional[CanonicalResponse]:
    """Pre-flight check using the documented max-order-size endpoint.

    For SELL orders the binding limit is the smallest price in the range
    (the SELL cap shrinks as the price rises relative to the short positions
    holding the account back). For BUY orders the binding limit is the
    largest price in the range. We probe both ends and compare against the
    largest child size at each end.
    """
    if not child_prices or not child_sizes:
        return None
    side_int = 0 if side_text == "buy" else 1
    if side_int == 1:  # sell — lowest price is the tightest end
        binding_price = min(child_prices)
        binding_idx = child_prices.index(binding_price)
    else:  # buy — highest price is the tightest end
        binding_price = max(child_prices)
        binding_idx = child_prices.index(binding_price)
    binding_size = abs(child_sizes[binding_idx])
    cap = _max_order_size(credentials, ch_id, side_int, binding_price, scaling_factor)
    if cap is None:
        return None  # probe failed; let the live submit surface the real error
    if binding_size > cap:
        return make_failure(
            operation="ladder", exchange=name, account=credentials.get("account", ""),
            code="LADDER_OVER_MAX_ORDER_SIZE",
            message=(
                f"child #{binding_idx} {side_text} size {binding_size} SOL exceeds "
                f"Aftermath's max-order-size cap {cap} SOL at price ${binding_price}. "
                f"This account cannot place this child at this price right now. "
                f"Reduce total_volume, narrow the price range toward lower "
                f"{'sell ' if side_int == 1 else 'buy '}capacity, or close/cover "
                f"existing positions to free up room."
            ),
        )
    return None


def _ladder(credentials: Dict[str, str], request: Mapping[str, Any]) -> CanonicalResponse:
    """Scale/ladder orders.

    The native ``place-scale-order`` endpoint does not appear in Aftermath's
    public spec, so we expand a ladder into a list of N individual limit
    orders and submit them in a single ``createOrders`` build call (the CCXT
    build path accepts an array of orders and Aftermath composes them into one
    PTB). After a LIVE submit we re-read ``/api/ccxt/myPendingOrders`` for
    the market to verify each expected child actually exists.
    """
    symbol = str(request.get("symbol") or "").strip()
    market = _find_market(credentials, symbol)
    ch_id = _ch_id(market) or _market_id(market) or symbol
    display_symbol = _market_symbol(market) or symbol
    count = int(request.get("order_count") or request.get("count") or 0)
    if count <= 0:
        raise ValueError("order_count must be positive")
    total_volume = request.get("total_volume") or request.get("volume")
    start_price = request.get("start_price")
    end_price = request.get("end_price")
    if total_volume is None or start_price is None or end_price is None:
        raise ValueError("ladder requires total_volume, start_price, and end_price")
    side = _side_text(request.get("side"))
    distribution = str(request.get("distribution") or "uniform").lower()
    try:
        weights = _ladder_distribution_weights(count, distribution)
    except ValueError:
        distribution = "uniform"
        weights = _ladder_distribution_weights(count, distribution)
    weights_total = sum(weights) or Decimal("1")
    start = _decimal(start_price)
    end = _decimal(end_price)
    price_step = (end - start) / Decimal(max(count - 1, 1))
    requested_total = _decimal(total_volume)
    child_prices: List[Decimal] = [start + price_step * Decimal(i) for i in range(count)]
    child_sizes: List[Decimal] = [
        (requested_total * w / weights_total) for w in weights
    ]
    # Quantize every child to Aftermath's tick/lot precision. Without this,
    # the build endpoint rejects every order with an opaque HTTP 500 because
    # unquantized amounts/prices don't fit the on-chain Move types.
    tick_inc = _decimal(_price_increment(market) or "0.01")
    lot_inc = _decimal(_size_increment(market) or "0.01")
    child_prices_q: List[Decimal] = [_quantize_floor(p, tick_inc) for p in child_prices]
    child_sizes_q: List[Decimal] = [_quantize_floor(s, lot_inc) for s in child_sizes]
    orders: List[Dict[str, Any]] = []
    reduce_only = bool(request.get("reduce_only", False))
    for price, size in zip(child_prices_q, child_sizes_q):
        orders.append({
            "chId": ch_id,
            "type": "limit",
            "side": side,
            "amount": float(size),
            "price": float(price),
            "reduceOnly": reduce_only,
        })
    build_payload: Dict[str, Any] = {
        "accountId": _resolve_cap_id(credentials),
        "deallocateFreeCollateral": False,
        "metadata": _build_metadata(credentials),
        "orders": orders,
    }
    expected_children = [
        {"price": float(p), "size": float(s), "side": side}
        for p, s in zip(child_prices_q, child_sizes_q)
    ]
    # --- Per-order minimum notional check (documented Aftermath rule) -------
    # Read the per-market ``minOrderUsdValue`` straight from marketParams.
    params = _market_params(market)
    try:
        min_order_usd_value = _decimal(params.get("minOrderUsdValue", "1.0"))
    except Exception:  # noqa: BLE001
        min_order_usd_value = Decimal("1.0")
    try:
        scaling_factor = _decimal(params.get("scalingFactor", "1"))
    except Exception:  # noqa: BLE001
        scaling_factor = Decimal("1")
    validation_error = _validate_children_min_notional(orders, min_order_usd_value)
    if validation_error is not None:
        return validation_error
    # --- max-order-size check (documented Aftermath endpoint) --------------
    capacity_error = _validate_ladder_capacity(
        credentials, ch_id, side, child_prices_q, child_sizes_q, scaling_factor,
    )
    if capacity_error is not None:
        return capacity_error
    resume = bool(request.get("resume"))
    if not resume:
        # Reject oversized ladders up front, before any child is built or
        # submitted. Resume re-runs this against its eligible child count after
        # restoring the persisted child states.
        pending_capacity_error = _validate_ladder_pending_capacity(credentials, market, count)
        if pending_capacity_error is not None:
            return pending_capacity_error
    build_payload: Dict[str, Any] = {
        "accountId": _resolve_cap_id(credentials),
        "deallocateFreeCollateral": False,
        "metadata": _build_metadata(credentials),
        "orders": orders,
    }
    if _is_dry_run(request):
        # Dry-run probes the entire ladder as a single ``orders[]`` PTB so the
        # wizard preview reflects what Aftermath's build endpoint will actually
        # accept. If it fails the wizard sees the exact HTTP 500 body or the
        # pre-flight validation error — not a blanket "Succeeded: 0 / Failed: N".
        try:
            build_response = _post_json(
                credentials, _BUILD_ROUTES["createOrders"], build_payload,
            )
            first_batch_accepted = bool(
                build_response.get("transactionBytes")
                if isinstance(build_response, Mapping)
                else False
            )
            first_batch_error: Optional[str] = None
        except Exception as exc:  # noqa: BLE001
            build_response = None
            first_batch_accepted = False
            first_batch_error = str(exc)
        batch_plan = [{
            "index": 0,
            "order_indices": list(range(count)),
            "notional_usd": str(sum(child_prices_q[i] * child_sizes_q[i] for i in range(count))),
        }]
        ladder_batches = [{
            "index": 0,
            "requested": count,
            "accepted": 0,
            "expected_children": expected_children,
            "batch_plan": batch_plan[0],
            "first_batch_accepted": first_batch_accepted,
            "first_batch_error": first_batch_error,
        }]
        ladder = CanonicalLadderResult(
            symbol=display_symbol,
            side=side,
            distribution=distribution,
            requested_order_count=count,
            submitted_order_count=0,
            requested_volume=str(total_volume),
            submitted_volume="0",
            batch_count=1,
            verified=False,
            status="dry_run",
            accepted_child_count=0,
            omitted_order_count=0,
            batches=ladder_batches,
        )
        dryrun_data = {
            "build_path": _BUILD_ROUTES["createOrders"],
            "submit_path": _SUBMIT_ROUTES["createOrders"],
            "payload": _safe_payload(build_payload),
            "preview": {
                "symbol": display_symbol,
                "side": side,
                "orders": count,
                "total_size": str(total_volume),
                "min_price": str(min(child_prices_q)),
                "max_price": str(max(child_prices_q)),
                "vwap": str(_ladder_vwap(child_prices_q, child_sizes_q)),
                "distribution": distribution,
            },
            "batch_count": 1,
            "batch_plan": batch_plan,
            "batches": ladder_batches,
            "expected_children": expected_children,
            "first_batch_accepted": first_batch_accepted,
            "first_batch_error": first_batch_error,
            "min_order_usd_value": str(min_order_usd_value),
            "quantization": {
                "tick_increment": str(tick_inc),
                "lot_increment": str(lot_inc),
                "requested_volume": str(total_volume),
                "quantized_total_volume": str(sum(child_sizes_q)),
            },
        }
        if first_batch_accepted:
            return _dryrun_success(
                "ladder", credentials, build_response,
                data=dryrun_data, ladder=ladder,
            )
        # Dry-run build failed → surface the exact reason instead of a
        # blanket "Succeeded: 0 / Failed: N".
        err_response = make_failure(
            operation="ladder", exchange=name,
            account=credentials.get("account", ""),
            code="LADDER_DRY_RUN_REJECTED",
            message=first_batch_error or "Aftermath rejected the build.",
            ladder=ladder,
        )
        object.__setattr__(err_response, "data", dryrun_data)
        return err_response
    # ---- LIVE branch -----------------------------------------------------
    submission_mode = _ladder_submission_mode()
    batch_size = _ladder_batch_size()
    batch_pause_seconds = _ladder_batch_pause_seconds()
    max_pending = _market_max_pending_orders(_market_params(market))
    ladder_id = _ladder_id(request, credentials, count)
    if submission_mode == "sequential":
        batch_plan = [
            {
                "batch": batch_no,
                "start_index": idx,
                "end_index": idx,
                "child_indices": [idx],
                "notional_usd": str(child_prices_q[idx] * child_sizes_q[idx]),
            }
            for batch_no, idx in enumerate(range(count), start=1)
        ]
    else:
        batch_plan = [
            {
                "batch": batch_no,
                "start_index": start,
                "end_index": min(start + batch_size, count) - 1,
                "child_indices": list(range(start, min(start + batch_size, count))),
                "notional_usd": str(
                    sum(child_prices_q[i] * child_sizes_q[i] for i in range(start, min(start + batch_size, count)))
                ),
            }
            for batch_no, start in enumerate(range(0, count, batch_size), start=1)
        ]
    batch_summaries: List[Dict[str, Any]] = []
    child_states: List[Dict[str, Any]] = [
        {
            "index": idx,
            "price": str(child_prices_q[idx]),
            "size": str(child_sizes_q[idx]),
            "state": "unsubmitted",
        }
        for idx in range(count)
    ]
    matched_rows: List[Dict[str, Any]] = []
    accepted_total = 0
    confirmed_volume = Decimal("0")
    unknown_volume = Decimal("0")
    failed_volume = Decimal("0")
    last_digest = ""
    first_error: Optional[str] = None
    failed_stage = "submit"
    any_failed = False
    attempted_end = -1
    verify_attempts = 0
    remaining_expected: List[Mapping[str, Any]] = []
    used_client_order_ids: set[str] = set()
    client_order_ids = _stamp_ladder_child_client_order_ids(
        ladder_id, child_states, orders, expected_children, used_client_order_ids,
    )
    progress_callback = request.get("on_progress")
    if not callable(progress_callback):
        progress_callback = None

    progress_started_at = time.monotonic()
    total_batches = len(batch_plan)
    progress_context: Dict[str, Any] = {}

    def _emit_progress(**payload: Any) -> None:
        common = {
            "placed": accepted_total,
            "total": count,
            "confirmed_volume": str(confirmed_volume),
            "quantized_total_volume": str(sum(child_sizes_q, Decimal("0"))),
            "symbol": display_symbol,
            "total_batches": total_batches,
            "unknown": sum(1 for child in child_states if child.get("state") == "unknown"),
            "failed": sum(1 for child in child_states if child.get("state") == "failed"),
            "unsubmitted": sum(1 for child in child_states if child.get("state") == "unsubmitted"),
            "elapsed_seconds": max(0, time.monotonic() - progress_started_at),
        }
        common.update(progress_context)
        common.update(payload)
        _aftermath_ladder_emit_progress(progress_callback, **common)

    resume = bool(request.get("resume"))
    restored_states = request.get("child_states")
    if resume and not isinstance(restored_states, list):
        journal_rows = _aftermath_ladder_load_journal(ladder_id)
        if journal_rows:
            restored_states = journal_rows[-1].get("child_states")
    eligible_indices: Optional[List[int]] = None
    if resume and isinstance(restored_states, list):
        for row in restored_states:
            if not isinstance(row, dict):
                continue
            try:
                idx = int(row.get("index"))
            except (TypeError, ValueError):
                continue
            if idx < 0 or idx >= count:
                continue
            state_name = str(row.get("state") or "").strip()
            if state_name in {"confirmed", "failed", "unknown", "unsubmitted"}:
                child_states[idx]["state"] = state_name
            if row.get("client_order_id"):
                child_states[idx]["client_order_id"] = str(row.get("client_order_id"))
                used_client_order_ids.add(str(row.get("client_order_id")))
            if row.get("order_id"):
                child_states[idx]["order_id"] = str(row.get("order_id"))
        _stamp_ladder_child_client_order_ids(
            ladder_id, child_states, orders, expected_children, used_client_order_ids,
        )
        accepted_total = sum(1 for child in child_states if child.get("state") == "confirmed")
        confirmed_volume = sum(
            (child_sizes_q[idx] for idx, child in enumerate(child_states) if child.get("state") == "confirmed"),
            Decimal("0"),
        )
        unknown_volume = sum(
            (child_sizes_q[idx] for idx, child in enumerate(child_states) if child.get("state") == "unknown"),
            Decimal("0"),
        )
        failed_volume = sum(
            (child_sizes_q[idx] for idx, child in enumerate(child_states) if child.get("state") == "failed"),
            Decimal("0"),
        )
        # --- resume eligibility & safety --------------------------------
        # Never resubmit confirmed children, never retry unknown outcomes
        # with a new transaction, and never regenerate/redistribute the
        # original ladder.
        def _resume_rejection(code: str, message: str) -> CanonicalResponse:
            rejected = make_failure(
                operation="ladder", exchange=name, account=credentials.get("account", ""),
                code=code, message=message,
            )
            object.__setattr__(rejected, "data", {
                "requested_order_count": count,
                "confirmed_order_count": accepted_total,
                "unknown_order_count": sum(1 for c in child_states if c.get("state") == "unknown"),
                "failed_order_count": sum(1 for c in child_states if c.get("state") == "failed"),
                "unsubmitted_order_count": sum(1 for c in child_states if c.get("state") == "unsubmitted"),
                "confirmed_volume": str(confirmed_volume),
                "unknown_volume": str(unknown_volume),
                "failed_volume": str(failed_volume),
                "resume_blocked": True,
            })
            return rejected

        if unknown_volume > 0:
            return _resume_rejection(
                "LADDER_RESUME_BLOCKED_UNKNOWN",
                "Cannot resume: one or more children have unknown transaction "
                "outcomes. Reconcile them before resuming; unknown children are "
                "never resubmitted from newly built transactions.",
            )
        eligible_indices = [
            i for i in range(count)
            if child_states[i].get("state") in {"unsubmitted", "failed"}
        ]
        if not eligible_indices:
            return _resume_rejection(
                "LADDER_RESUME_NOTHING_TO_DO",
                "Nothing to resume: every child is already confirmed.",
            )
        batch_plan = _build_ladder_batch_plan(
            eligible_indices, submission_mode, batch_size, child_prices_q, child_sizes_q,
        )
        total_batches = len(batch_plan)
        # Fresh order-capacity preflight against the eligible (not full) count.
        cap_info = _ladder_capacity_info(credentials, market)
        if not cap_info["verified_capacity"]:
            return _resume_rejection(
                "LADDER_RESUME_INSUFFICIENT_CAPACITY",
                "Cannot resume: the market's pending-order capacity could not be verified.",
            )
        if int(cap_info["available_slots"]) < len(eligible_indices):
            return _resume_rejection(
                "LADDER_RESUME_INSUFFICIENT_CAPACITY",
                (
                    f"Cannot resume: {len(eligible_indices)} children remain but only "
                    f"{cap_info['available_slots']} order slots are available "
                    f"({cap_info['existing_pending_orders']} already open of "
                    f"{cap_info['max_pending_orders']}). Cancel or wait for orders to "
                    "fill before resuming."
                ),
            )

    client_order_ids = _stamp_ladder_child_client_order_ids(
        ladder_id, child_states, orders, expected_children, used_client_order_ids,
    )
    pending_unsubmitted = (
        len(eligible_indices)
        if eligible_indices is not None
        else sum(1 for child in child_states if child.get("state") == "unsubmitted")
    )
    _emit_progress(status="gas preflight", current_child=1 if count else 0)
    gas_error = _validate_sui_direct_ladder_gas(credentials, pending_unsubmitted)
    if gas_error is not None:
        _emit_progress(status="gas preflight rejected", error=str(getattr(gas_error, "message", "")))
        return gas_error

    if ladder_id in _LADDER_IN_FLIGHT:
        return make_failure(
            operation="ladder",
            exchange=name,
            account=credentials.get("account", ""),
            code="LADDER_ALREADY_RUNNING",
            message="This Aftermath ladder is already executing. Wait for it to finish before confirming again.",
        )
    _LADDER_IN_FLIGHT.add(ladder_id)

    try:
        for plan in batch_plan:
            batch_no = int(plan["batch"])
            indices = list(plan["child_indices"])
            progress_context.clear()
            progress_context.update({
                "batch": batch_no,
                "child_start": indices[0] + 1,
                "child_end": indices[-1] + 1,
                "current_child": indices[0] + 1,
            })
            if submission_mode == "sequential":
                child_index = indices[0]
                prior_state = str(child_states[child_index].get("state") or "unsubmitted")
                if prior_state == "confirmed":
                    continue
                if prior_state == "unknown":
                    any_failed = True
                    first_error = first_error or (
                        "Incomplete ladder has uncertain children; they were not resubmitted."
                    )
                    failed_stage = "submit"
                    break
            if batch_no > 1 and batch_pause_seconds > 0:
                _emit_progress(status="inter-batch waiting", backoff_seconds=batch_pause_seconds)
                time.sleep(batch_pause_seconds)
            batch_orders = [orders[i] for i in indices]
            batch_expected = [expected_children[i] for i in indices]
            effective_batch_size = 1 if submission_mode == "sequential" else batch_size
            attempted_end = indices[-1]
            # Per-batch capacity recheck: concurrent external orders may have
            # consumed slots since the preflight. Stop before building this
            # batch; its children stay unsubmitted, never failed.
            if max_pending is not None:
                live_open_now = _ladder_open_order_count(credentials, ch_id)
                if live_open_now is None or live_open_now + len(indices) > max_pending:
                    any_failed = True
                    failed_stage = "capacity"
                    first_error = first_error or (
                        "Aftermath pending-order capacity changed during execution; the remaining "
                        "children were not submitted and can be resumed after slots are freed."
                    )
                    break
            preexisting_ids = order_ids_from_live(_open_orders_for(credentials, ch_id))
            client_order_id = ""
            if submission_mode == "sequential":
                child_index = indices[0]
                client_order_id = str(child_states[child_index].get("client_order_id") or "").strip()
                if not client_order_id:
                    client_order_id = _ladder_client_order_id(ladder_id, child_index, used_client_order_ids)
                child_states[child_index]["client_order_id"] = client_order_id
                batch_payload = {
                    "accountId": _resolve_cap_id(credentials),
                    "deallocateFreeCollateral": False,
                    "metadata": _build_metadata(credentials),
                    "orders": [batch_orders[0]],
                }
                child_request: Dict[str, Any] = {
                    "symbol": display_symbol,
                    "side": side,
                    "order_type": "limit",
                    "volume": batch_orders[0]["amount"],
                    "price": batch_orders[0]["price"],
                    "dry_run": False,
                    "client_order_id": client_order_id,
                    "persist_meta": {
                        "execution_id": ladder_id,
                        "child_indices": indices,
                        "client_order_ids": [client_order_id],
                    },
                    "on_progress": lambda payload: _emit_progress(**payload),
                }
                honor_retry_after(_SUBMIT_ROUTES["createOrders"])
                retry_attempt = 0
                submit_result = None
                _emit_progress(
                    current_child=child_index + 1,
                    status="waiting for exchange",
                    client_order_id=client_order_id,
                )
                try:
                    submit_result = _new_order(credentials, child_request)
                except Exception as exc:  # noqa: BLE001
                    error_text = str(exc)
                    first_error = first_error or error_text
                    failed_stage = _aftermath_ladder_failure_stage(error_text)
                    retryable = not _aftermath_ladder_definitive_pre_exec_failure(failed_stage) and _aftermath_ladder_retryable_submit_error(error_text)
                    if retryable:
                        note_retry_after(_SUBMIT_ROUTES["createOrders"], error_text)
                    child_states[child_index].update({"state": "unknown" if retryable or not _aftermath_ladder_definitive_pre_exec_failure(failed_stage) else "failed", "client_order_id": client_order_id})
                    _append_aftermath_write_log(
                        {
                            "operation": "ladder_journal",
                            "ladder_id": ladder_id,
                            "execution_id": ladder_id,
                            "batch": batch_no,
                            "batch_size": 1,
                            "child_indices": indices,
                            "child_orders": [{**orders[i], "clientOrderId": client_order_id} for i in indices],
                            "accepted_order_ids": [],
                            "child_states": [dict(child_states[i]) for i in indices],
                            "cumulative_confirmed_count": accepted_total,
                            "cumulative_confirmed_volume": str(confirmed_volume),
                            "remaining_unsubmitted_count": count - (attempted_end + 1),
                            "remaining_unsubmitted_volume": str(sum(child_sizes_q[(attempted_end + 1):])),
                            "transaction_digest": "",
                            "execution_status": "unknown" if retryable else "failed",
                            "verification_result": "unknown",
                            "failed_stage": failed_stage,
                            "retry_attempt": retry_attempt,
                            "recovery_note": _SUI_SIGNED_TX_RESUBMIT_IDEMPOTENT,
                            "request": _safe_payload({**batch_payload, "orders": [{**batch_orders[0], "clientOrderId": client_order_id}]}),
                            "response": {"error": error_text},
                        }
                    )
                    if _aftermath_ladder_definitive_pre_exec_failure(failed_stage) or not retryable:
                        any_failed = True
                        if _aftermath_ladder_definitive_pre_exec_failure(failed_stage):
                            child_states[child_index]["state"] = "failed"
                            failed_volume += child_sizes_q[child_index]
                        else:
                            unknown_volume += child_sizes_q[child_index]
                        batch_summaries.append(
                            {
                                "batch": batch_no,
                                "requested": len(indices),
                                "accepted": 0,
                                "transaction_digest": "",
                                "verify_attempts": verify_attempts,
                                "verification_remaining_count": len(remaining_expected),
                                "error": error_text,
                                "status": "failed",
                                "verification_result": "failed" if _aftermath_ladder_definitive_pre_exec_failure(failed_stage) else "unknown",
                                "failed_stage": failed_stage,
                                "build_path": _BUILD_ROUTES["createOrders"],
                                "submit_path": _SUBMIT_ROUTES["createOrders"],
                                "build_payload": _safe_payload({**batch_payload, "orders": [{**batch_orders[0], "clientOrderId": client_order_id}]}),
                                "child_indices": indices,
                                "child_states": [dict(child_states[i]) for i in indices],
                                "client_order_ids": [client_order_id],
                            }
                        )
                        submit_result = None
                    else:
                        while True:
                            _emit_progress(current_child=child_index + 1, status="reconciling", client_order_id=client_order_id)
                            accepted, rows, verify_attempts, remaining_expected = _verify_ladder_children(
                                credentials, ch_id, batch_expected, exclude_order_ids=preexisting_ids
                            )
                            if accepted == len(indices):
                                submit_result = make_success(
                                    operation="new_order",
                                    exchange=name,
                                    account=credentials.get("account", ""),
                                    data={"reconciled_after_transient_error": True},
                                )
                                object.__setattr__(
                                    submit_result,
                                    "order",
                                    CanonicalOrderResult(
                                        symbol=display_symbol,
                                        side=side,
                                        order_type="limit",
                                        requested_volume=str(batch_orders[0]["amount"]),
                                        requested_price=str(batch_orders[0]["price"]),
                                        submitted_volume=str(batch_orders[0]["amount"]),
                                        submitted_price=str(batch_orders[0]["price"]),
                                        verified=True,
                                        status="submitted",
                                        exchange_order_id=str((rows[0] or {}).get("order_id") or "") or None,
                                    ),
                                )
                                break
                            if retry_attempt >= 3:
                                any_failed = True
                                unknown_volume += child_sizes_q[child_index]
                                child_states[child_index]["state"] = "unknown"
                                batch_summaries.append(
                                    {
                                        "batch": batch_no,
                                        "requested": len(indices),
                                        "accepted": 0,
                                        "transaction_digest": "",
                                        "verify_attempts": verify_attempts,
                                        "verification_remaining_count": len(remaining_expected),
                                        "error": error_text,
                                        "status": "failed",
                                        "verification_result": "unknown",
                                        "failed_stage": failed_stage,
                                        "build_path": _BUILD_ROUTES["createOrders"],
                                        "submit_path": _SUBMIT_ROUTES["createOrders"],
                                        "build_payload": _safe_payload({**batch_payload, "orders": [{**batch_orders[0], "clientOrderId": client_order_id}]}),
                                        "child_indices": indices,
                                        "child_states": [dict(child_states[i]) for i in indices],
                                        "client_order_ids": [client_order_id],
                                    }
                                )
                                submit_result = None
                                break
                            backoff = _aftermath_retry_backoff_seconds(error_text, retry_attempt)
                            _emit_progress(
                                current_child=child_index + 1,
                                status="reconciling",
                                backoff_seconds=backoff,
                                client_order_id=client_order_id,
                            )
                            if backoff > 0:
                                time.sleep(backoff)
                            retry_attempt += 1
                if submit_result is None:
                    break
                submit_response = {"digest": str(getattr(getattr(submit_result, "order", None), "exchange_order_id", "") or ""), "txDigest": str(getattr(getattr(submit_result, "order", None), "exchange_order_id", "") or "")}
                submit = {"submit_response": submit_response}
            else:
                batch_payload = {
                    "accountId": _resolve_cap_id(credentials),
                    "deallocateFreeCollateral": False,
                    "metadata": _build_metadata(credentials),
                    "orders": batch_orders,
                }
                try:
                    submit = _sign_and_submit(
                        credentials,
                        "createOrders",
                        batch_payload,
                        persist_meta={
                            "execution_id": ladder_id,
                            "child_indices": indices,
                            "client_order_ids": [
                                str(order.get("clientOrderId") or "")
                                for order in batch_orders
                                if order.get("clientOrderId")
                            ],
                        },
                        progress_callback=lambda payload: _emit_progress(**payload),
                    )
                except Exception as exc:  # noqa: BLE001
                    error_text = str(exc)
                    any_failed = True
                    first_error = first_error or error_text
                    failed_stage = _aftermath_ladder_failure_stage(error_text)
                    for idx in indices:
                        child_states[idx]["state"] = "failed" if _aftermath_ladder_definitive_pre_exec_failure(failed_stage) else "unknown"
                    if _aftermath_ladder_definitive_pre_exec_failure(failed_stage):
                        failed_volume += sum(child_sizes_q[i] for i in indices)
                    else:
                        unknown_volume += sum(child_sizes_q[i] for i in indices)
                    batch_record = {
                        "batch": batch_no,
                        "requested": len(indices),
                        "accepted": 0,
                        "transaction_digest": "",
                        "verify_attempts": verify_attempts,
                        "verification_remaining_count": len(remaining_expected),
                        "error": error_text,
                        "status": "failed",
                        "verification_result": "failed" if _aftermath_ladder_definitive_pre_exec_failure(failed_stage) else "unknown",
                        "failed_stage": failed_stage,
                        "build_path": _BUILD_ROUTES["createOrders"],
                        "submit_path": _SUBMIT_ROUTES["createOrders"],
                        "build_payload": _safe_payload(batch_payload),
                        "child_indices": indices,
                        "child_states": [dict(child_states[i]) for i in indices],
                    }
                    batch_summaries.append(batch_record)
                    _append_aftermath_write_log(
                        {
                            "operation": "ladder_journal",
                            "ladder_id": ladder_id,
                            "batch": batch_no,
                            "batch_size": effective_batch_size,
                            "child_indices": indices,
                            "child_orders": [orders[i] for i in indices],
                            "accepted_order_ids": [],
                            "child_states": [dict(child_states[i]) for i in indices],
                            "cumulative_confirmed_count": accepted_total,
                            "cumulative_confirmed_volume": str(confirmed_volume),
                            "remaining_unsubmitted_count": count - (attempted_end + 1),
                            "remaining_unsubmitted_volume": str(sum(child_sizes_q[(attempted_end + 1):])),
                            "transaction_digest": "",
                            "execution_status": "failed",
                            "verification_result": "failed" if _aftermath_ladder_definitive_pre_exec_failure(failed_stage) else "unknown",
                            "failed_stage": failed_stage,
                            "request": _safe_payload(batch_payload),
                            "response": {"error": error_text},
                        }
                    )
                    break

            submit_response = submit.get("submit_response") if isinstance(submit, Mapping) else None
            digest = ""
            if isinstance(submit_response, Mapping):
                candidate = str(submit_response.get("transaction_digest") or submit.get("transaction_digest") or "")
                if _looks_like_sui_transaction_digest(candidate):
                    digest = candidate
            last_digest = digest or last_digest
            _emit_progress(status="verifying")
            accepted, rows, verify_attempts, remaining_expected = _verify_ladder_children(
                credentials, ch_id, batch_expected, exclude_order_ids=preexisting_ids, transaction_digest=digest
            )
            matched_rows.extend(rows)
            accepted_total += accepted
            confirmed_rows = rows[:accepted]
            if accepted == len(indices):
                confirmed_volume += sum(child_sizes_q[i] for i in indices)
                for idx, row in zip(indices, confirmed_rows):
                    child_states[idx].update({"state": "confirmed", "order_id": row.get("order_id", ""), "client_order_id": child_states[idx].get("client_order_id", "")})
                batch_record = {
                    "batch": batch_no,
                    "requested": len(indices),
                    "accepted": accepted,
                    "transaction_digest": digest,
                    "verify_attempts": verify_attempts,
                    "verification_remaining_count": len(remaining_expected),
                    "status": "submitted",
                    "verification_result": "verified",
                    "failed_stage": None,
                    "build_path": _BUILD_ROUTES["createOrders"],
                    "submit_path": _SUBMIT_ROUTES["createOrders"],
                    "build_payload": _safe_payload(batch_payload),
                    "child_indices": indices,
                    "accepted_order_ids": [row.get("order_id", "") for row in confirmed_rows if row.get("order_id")],
                    "child_states": [dict(child_states[i]) for i in indices],
                    "client_order_ids": [child_states[i].get("client_order_id", "") for i in indices if child_states[i].get("client_order_id")],
                }
                batch_summaries.append(batch_record)
                _append_aftermath_write_log(
                    {
                        "operation": "ladder_journal",
                        "ladder_id": ladder_id,
                        "batch": batch_no,
                        "batch_size": effective_batch_size,
                        "child_indices": indices,
                        "child_orders": [orders[i] for i in indices],
                        "accepted_order_ids": [row.get("order_id", "") for row in confirmed_rows if row.get("order_id")],
                        "child_states": [dict(child_states[i]) for i in indices],
                        "cumulative_confirmed_count": accepted_total,
                        "cumulative_confirmed_volume": str(confirmed_volume),
                        "remaining_unsubmitted_count": count - (attempted_end + 1),
                        "remaining_unsubmitted_volume": str(sum(child_sizes_q[(attempted_end + 1):])),
                        "transaction_digest": digest,
                        "execution_status": "submitted",
                        "verification_result": "verified",
                        "failed_stage": None,
                        "request": _safe_payload(batch_payload),
                        "response": _sanitize_write_log_value(submit_response if isinstance(submit_response, Mapping) else {"value": submit_response}),
                    }
                )
                _emit_progress(status="batch verified", milestone=True)
                continue

            any_failed = True
            failed_stage = "verify"
            first_error = first_error or (digest or "Aftermath verification did not confirm every child")
            unknown_volume += sum(child_sizes_q[i] for i in indices[accepted:])
            confirmed_volume += sum(child_sizes_q[i] for i in indices[:accepted])
            for idx, row in zip(indices, confirmed_rows):
                child_states[idx].update({"state": "confirmed", "order_id": row.get("order_id", ""), "client_order_id": child_states[idx].get("client_order_id", "")})
            for idx in indices[accepted:]:
                child_states[idx]["state"] = "unknown"
            batch_record = {
                "batch": batch_no,
                "requested": len(indices),
                "accepted": accepted,
                "transaction_digest": digest,
                "verify_attempts": verify_attempts,
                "verification_remaining_count": len(remaining_expected),
                "status": "partial",
                "verification_result": "partial",
                "failed_stage": "verify",
                "build_path": _BUILD_ROUTES["createOrders"],
                "submit_path": _SUBMIT_ROUTES["createOrders"],
                "build_payload": _safe_payload(batch_payload),
                "child_indices": indices,
                "accepted_order_ids": [row.get("order_id", "") for row in confirmed_rows if row.get("order_id")],
                "child_states": [dict(child_states[i]) for i in indices],
                "client_order_ids": [child_states[i].get("client_order_id", "") for i in indices if child_states[i].get("client_order_id")],
            }
            batch_summaries.append(batch_record)
            _append_aftermath_write_log(
                {
                    "operation": "ladder_journal",
                    "ladder_id": ladder_id,
                    "batch": batch_no,
                    "batch_size": effective_batch_size,
                    "child_indices": indices,
                    "child_orders": [orders[i] for i in indices],
                    "accepted_order_ids": [row.get("order_id", "") for row in confirmed_rows if row.get("order_id")],
                    "child_states": [dict(child_states[i]) for i in indices],
                    "cumulative_confirmed_count": accepted_total,
                    "cumulative_confirmed_volume": str(confirmed_volume),
                    "remaining_unsubmitted_count": count - (attempted_end + 1),
                    "remaining_unsubmitted_volume": str(sum(child_sizes_q[(attempted_end + 1):])),
                    "transaction_digest": digest,
                    "execution_status": "partial",
                    "verification_result": "partial",
                    "failed_stage": "verify",
                    "request": _safe_payload(batch_payload),
                    "response": _sanitize_write_log_value(submit_response if isinstance(submit_response, Mapping) else {"value": submit_response}),
                }
            )
            _emit_progress(status="partial verification", milestone=True)
            break

    finally:
        _LADDER_IN_FLIGHT.discard(ladder_id)

    confirmed_count = sum(1 for child in child_states if child.get("state") == "confirmed")
    unknown_count = sum(1 for child in child_states if child.get("state") == "unknown")
    rejected_count = sum(1 for child in child_states if child.get("state") == "failed")
    not_attempted_count = sum(1 for child in child_states if child.get("state") == "unsubmitted")
    confirmed_volume = sum(child_sizes_q[idx] for idx, child in enumerate(child_states) if child.get("state") == "confirmed")
    unknown_volume = sum(child_sizes_q[idx] for idx, child in enumerate(child_states) if child.get("state") == "unknown")
    failed_volume = sum(child_sizes_q[idx] for idx, child in enumerate(child_states) if child.get("state") == "failed")
    not_attempted_volume = sum(child_sizes_q[idx] for idx, child in enumerate(child_states) if child.get("state") == "unsubmitted")
    verified = confirmed_count == count and confirmed_count > 0 and not any_failed
    submitted_volume = confirmed_volume
    partial = confirmed_count > 0 and (not_attempted_count > 0 or unknown_count > 0 or rejected_count > 0)
    all_failed = confirmed_count == 0 and any_failed and bool(first_error)
    failure_code = None
    if all_failed:
        if failed_stage == "verify":
            failure_code = "LADDER_VERIFICATION_TIMEOUT"
        elif first_error and any(token in first_error.lower() for token in ("502", "503", "timeout", "origin_bad_gateway", "submit")):
            failure_code = "LADDER_SUBMISSION_UNKNOWN"
        else:
            failure_code = "LADDER_BUILD_FAILED"
    failures_list = [
        {
            "batch": b.get("batch"),
            "requested": b.get("requested"),
            "error": b.get("error") or "",
            "code": "AFTERMATH_BUILD_OR_SUBMIT_FAILED",
            "build_payload": b.get("build_payload") or {},
        }
        for b in batch_summaries
        if b.get("status") in {"failed", "partial"}
    ]
    ladder = CanonicalLadderResult(
        symbol=display_symbol,
        side=side,
        distribution=distribution,
        requested_order_count=count,
        submitted_order_count=confirmed_count,
        requested_volume=str(total_volume),
        submitted_volume=str(submitted_volume),
        batch_count=len(batch_summaries),
        verified=verified,
        partial=partial,
        status="submitted" if verified else ("partial" if confirmed_count > 0 else "failed"),
        accepted_child_count=confirmed_count,
        omitted_order_count=max(0, count - confirmed_count),
        child_order_ids=[r["order_id"] for r in matched_rows if r.get("order_id")],
        batches=batch_summaries,
        rejected_child_count=rejected_count,
        uncertain_child_count=unknown_count,
        not_attempted_child_count=not_attempted_count,
    )
    final_data = {
        "build_path": _BUILD_ROUTES["createOrders"],
        "submit_path": _SUBMIT_ROUTES["createOrders"],
        "operation": "ladder",
        "requested_order_count": count,
        "submitted_order_count": confirmed_count,
        "confirmed_order_count": confirmed_count,
        "unknown_order_count": unknown_count,
        "unsubmitted_order_count": not_attempted_count,
        "failed_order_count": rejected_count,
        "verified": verified,
        "partial": partial,
        "verified_via": "/api/ccxt/myPendingOrders",
        "failures": failures_list,
        "first_error": first_error,
        "failed_stage": failed_stage if any_failed else None,
        "failure_code": failure_code,
        "batch_size": batch_size,
        "batch_pause_seconds": batch_pause_seconds,
        "submission_mode": submission_mode,
        "verify_attempts": max((b.get("verify_attempts") or 0) for b in batch_summaries) if batch_summaries else 0,
        "batch_plan": batch_plan,
        "batches": batch_summaries,
        "child_orders": orders,
        "child_states": child_states,
        "transaction_digest": last_digest,
        "last_successful_digest": last_digest,
        "failed_transaction_digest": "",
        "accepted_order_ids": ladder.child_order_ids or [],
        "matched_children": matched_rows,
        "confirmed_volume": str(confirmed_volume),
        "unknown_volume": str(unknown_volume),
        "failed_volume": str(failed_volume),
        "unsubmitted_volume": str(not_attempted_volume),
        "quantization": {
            "tick_increment": str(tick_inc),
            "lot_increment": str(lot_inc),
            "requested_volume": str(total_volume),
            "quantized_total_volume": str(sum(child_sizes_q)),
        },
        "preview": {
            "symbol": display_symbol,
            "side": side,
            "orders": count,
            "total_size": str(total_volume),
            "min_price": str(min(child_prices_q)),
            "max_price": str(max(child_prices_q)),
            "vwap": str(_ladder_vwap(child_prices_q, child_sizes_q)),
            "distribution": distribution,
        },
        "ladder_id": ladder_id,
        "execution_id": ladder_id,
        "not_attempted_child_count": not_attempted_count,
        "uncertain_child_count": unknown_count,
        "rejected_child_count": rejected_count,
    }
    _append_aftermath_write_log(
        {
            "operation": "ladder_journal",
            "ladder_id": ladder_id,
            "execution_id": ladder_id,
            "batch": 0,
            "batch_size": batch_size,
            "child_indices": list(range(count)),
            "child_orders": orders,
            "accepted_order_ids": ladder.child_order_ids or [],
            "child_states": child_states,
            "cumulative_confirmed_count": accepted_total,
            "cumulative_confirmed_volume": str(confirmed_volume),
            "remaining_unsubmitted_count": not_attempted_count,
            "remaining_unsubmitted_volume": str(not_attempted_volume),
            "transaction_digest": last_digest,
            "execution_status": "submitted" if verified else ("partial" if partial else ("failed" if all_failed else "unknown")),
            "verification_result": "verified" if verified else ("partial" if partial else "unknown"),
            "failed_stage": failed_stage if any_failed else None,
            "request": {
                "symbol": display_symbol,
                "side": side,
                "distribution": distribution,
                "requested_order_count": count,
                "requested_volume": str(total_volume),
                "batch_size": batch_size,
                "batch_pause_seconds": batch_pause_seconds,
                "submission_mode": submission_mode,
                "ladder_id": ladder_id,
            },
            "response": _sanitize_write_log_value(final_data),
        }
    )
    if all_failed:
        err_payload = first_error or "Aftermath rejected every batch; no transactions were submitted."
        error_response = make_failure(
            operation="ladder",
            exchange=name,
            account=credentials.get("account", ""),
            code=str(failure_code or "LADDER_BUILD_FAILED"),
            message=err_payload,
            ladder=ladder,
        )
        object.__setattr__(error_response, "data", final_data)
        return error_response
    return _live_success(
        "ladder",
        credentials,
        {"submit_path": _SUBMIT_ROUTES["createOrders"], "submit_response": {"digest": last_digest}, "build_path": _BUILD_ROUTES["createOrders"]},
        data=final_data,
        ladder=ladder,
    )


def _ladder_vwap(prices: Sequence[Decimal], sizes: Sequence[Decimal]) -> Decimal:
    """Size-weighted VWAP for the generated child orders."""
    total_size = sum((abs(s) for s in sizes), Decimal("0"))
    if total_size == 0:
        return Decimal("0")
    return sum((abs(s) * p for p, s in zip(prices, sizes)), Decimal("0")) / total_size


def _open_orders_for(credentials: Dict[str, str], ch_id: str) -> List[Dict[str, Any]]:
    """Read live CCXT-shaped open orders for one market on this account.

    Wraps :func:`_pending_orders_for_market` (which is keyed by market id) so
    the cancel and ladder verification paths can both list open orders for a
    given ``ch_id``.
    """
    if not ch_id:
        return []
    return _pending_orders_for_market(credentials, ch_id)


def _resolve_open_order_ids(
    credentials: Dict[str, str],
    symbol: str,
    side: Optional[str],
    explicit_ids: Optional[Sequence[str]] = None,
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Resolve live open orders to cancel for a wizard ``cancel_order_group`` call.

    Returns ``(display_symbol, ch_id, open_orders)`` where ``open_orders`` is
    the list of CCXT-shaped rows for the resolved market (filtered by
    ``side`` if provided). If ``explicit_ids`` is non-empty the explicit list
    is preserved and the live lookup is used only as a verification source.
    """
    display_symbol = str(symbol or "").strip()
    if not display_symbol:
        raise ValueError("cancel_orders requires symbol")
    market = _find_market(credentials, display_symbol)
    ch_id = _ch_id(market) or _market_id(market) or display_symbol
    resolved_symbol = _market_symbol(market) or display_symbol
    open_orders = _open_orders_for(credentials, ch_id)
    side_filter = _side_text(side) if side else ""
    if side_filter:
        open_orders = [o for o in open_orders if str(o.get("side") or "").lower() == side_filter]
    return resolved_symbol, ch_id, open_orders


def _normalize_order_id(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > 1 and text.endswith("n") and text[:-1].isdigit():
        return text[:-1]
    return text


def _cancel_id_chunks(order_ids: Sequence[str]) -> List[List[str]]:
    rows = [oid for oid in (_normalize_order_id(x) for x in order_ids) if oid]
    size = max(1, int(AFTERMATH_MAX_ORDERS_PER_PTB))
    return [rows[i : i + size] for i in range(0, len(rows), size)]


def _cancel_submit_accepted(submit_response: Any) -> bool:
    """True only when the submit body shows an executed cancel, not mere HTTP 200."""
    if submit_response is None:
        return False
    if isinstance(submit_response, list):
        if not submit_response:
            return False
        for item in submit_response:
            if not isinstance(item, Mapping):
                return False
            status = str(item.get("status") or "").lower()
            if status in {"error", "rejected", "expired", "failed", "failure"}:
                return False
        return True
    if not isinstance(submit_response, Mapping):
        return False
    if submit_response.get("success") is False:
        return False
    err = submit_response.get("error")
    if err:
        return False
    effects = submit_response.get("effects")
    if isinstance(effects, Mapping):
        status = effects.get("status")
        if isinstance(status, Mapping):
            if status.get("error"):
                return False
            flag = str(status.get("status") or "").lower()
            if flag in {"failure", "failed", "error"}:
                return False
        elif isinstance(status, str) and status.lower() in {"failure", "failed", "error"}:
            return False
    digest = str(submit_response.get("digest") or submit_response.get("txDigest") or "").strip()
    return bool(digest)


def _verify_cancellations(
    credentials: Dict[str, str],
    ch_id: str,
    targeted_ids: Sequence[str],
) -> Tuple[int, int, List[str]]:
    """Re-read open orders and report how many of the targeted ids are gone.

    Returns ``(cancelled_count, remaining_count, remaining_ids)``.
    Raises on a failed pending-order read so callers can mark verification unknown.
    """
    wanted = [_normalize_order_id(tid) for tid in targeted_ids if _normalize_order_id(tid)]
    if not ch_id or not wanted:
        return 0, 0, []
    remaining_orders = _pending_orders_for_market(credentials, ch_id, strict=True)
    remaining_ids = {
        _normalize_order_id(o.get("id") or o.get("orderId"))
        for o in remaining_orders
        if isinstance(o, Mapping)
    }
    remaining = [tid for tid in wanted if tid in remaining_ids]
    cancelled = len(wanted) - len(remaining)
    return cancelled, len(remaining), remaining


def _submission_digest_and_status(submission: Any) -> Tuple[str, str]:
    """Extract the best-effort digest/status pair from a submit response."""
    digest = ""
    status = ""
    if isinstance(submission, Mapping):
        digest = str(
            submission.get("digest")
            or submission.get("txDigest")
            or submission.get("effects_digest")
            or ""
        )
        raw_status = submission.get("execution_status") or submission.get("status")
        effects = submission.get("effects")
        if not raw_status and isinstance(effects, Mapping):
            raw_status = effects.get("status") or effects.get("executionStatus")
            if not digest:
                digest = str(effects.get("digest") or "")
        if raw_status is None and submission.get("success") is False:
            raw_status = "failed"
        status = str(raw_status or "").strip().lower()
    elif isinstance(submission, Sequence) and submission:
        first = submission[0]
        if isinstance(first, Mapping):
            digest, status = _submission_digest_and_status(first)
    return digest, status


def _poll_authoritative_state(
    read_fn,
    remaining_fn,
    *,
    attempts: int = _REMOVAL_VERIFY_ATTEMPTS,
    delay_seconds: float = _REMOVAL_VERIFY_DELAY_SECONDS,
) -> Tuple[int, Any, List[str]]:
    """Poll authoritative state until ``remaining_fn`` returns no remaining ids."""
    last_value: Any = None
    last_remaining: List[str] = []
    for attempt in range(1, attempts + 1):
        last_value = read_fn()
        last_remaining = list(remaining_fn(last_value) or [])
        if not last_remaining:
            return attempt, last_value, last_remaining
        if attempt < attempts:
            time.sleep(delay_seconds * attempt)
    return attempts, last_value, last_remaining


def _log_cancel_group(
    credentials: Mapping[str, str],
    *,
    symbol: str,
    side: str,
    targeted: int,
    cancelled: int,
    remaining: int,
    dry_run: bool,
    outcome: str,
    error: str = "",
) -> None:
    logger.warning(
        "Aftermath cancel_order_group account=%s symbol=%s side=%s targeted=%s cancelled=%s remaining=%s dry_run=%s outcome=%s error=%s",
        credentials.get("account", ""),
        symbol,
        side,
        targeted,
        cancelled,
        remaining,
        dry_run,
        outcome,
        _redact_credentials(error, dict(credentials)) if error else "",
    )


def _cancel_orders(credentials: Dict[str, str], request: Mapping[str, Any]) -> CanonicalResponse:
    symbol = str(request.get("symbol") or "").strip()
    side = request.get("side")
    side_text = _side_text(side) if side else ""
    display_symbol = symbol
    ch_id = ""
    open_orders: List[Dict[str, Any]] = []
    explicit_ids = [_normalize_order_id(x) for x in _order_ids_from_request(request) if _normalize_order_id(x)]
    dry_run = _is_dry_run(request)
    try:
        resolved_symbol, ch_id, open_orders = _resolve_open_order_ids(credentials, symbol, side)
        display_symbol = resolved_symbol
    except ValueError:
        if not explicit_ids:
            cancel = CanonicalCancelGroupResult(
                symbol=symbol or "",
                side=side_text,
                targeted_order_count=0,
                cancelled_order_count=0,
                confirmed_absent_count=0,
                remaining_target_count=0,
                verified=False,
                status="no_open_orders",
                batch_count=0,
                requested_cancel_count=0,
                verified_cancel_count=0,
            )
            _log_cancel_group(
                credentials, symbol=symbol, side=side_text, targeted=0, cancelled=0,
                remaining=0, dry_run=dry_run, outcome="no_open_orders",
            )
            return make_success(
                operation="cancel_order_group",
                exchange=name,
                account=credentials.get("account", ""),
                data={"status": "no_open_orders", "symbol": symbol, "side": side_text},
                cancel_group=cancel,
            )
    live_ids = [
        _normalize_order_id(o.get("id") or o.get("orderId"))
        for o in open_orders
        if _normalize_order_id(o.get("id") or o.get("orderId"))
    ]
    live_set = set(live_ids)
    if explicit_ids:
        targeted_ids = list(dict.fromkeys(explicit_ids))
    else:
        targeted_ids = list(dict.fromkeys(live_ids))
    already_absent = [oid for oid in targeted_ids if oid not in live_set]
    to_cancel = [oid for oid in targeted_ids if oid in live_set]

    def _result(
        *,
        cancelled: int,
        remaining: int,
        verified: bool,
        status: str,
        batch_count: int,
        success: bool,
        verify_attempts: int = 0,
        error: str = "",
        digest: str = "",
        remaining_ids: Optional[List[str]] = None,
        data_extra: Optional[Dict[str, Any]] = None,
    ) -> CanonicalResponse:
        cancel = CanonicalCancelGroupResult(
            symbol=display_symbol,
            side=side_text,
            targeted_order_count=len(targeted_ids),
            cancelled_order_count=cancelled,
            confirmed_absent_count=cancelled + len(already_absent) if status != "dry_run" else 0,
            remaining_target_count=remaining,
            verified=verified,
            partial=remaining > 0 and cancelled > 0,
            status=status,
            batch_count=batch_count,
            requested_cancel_count=len(targeted_ids),
            verified_cancel_count=cancelled,
            exchange_reason=error or None,
        )
        _log_cancel_group(
            credentials,
            symbol=display_symbol,
            side=side_text,
            targeted=len(targeted_ids),
            cancelled=cancelled,
            remaining=remaining,
            dry_run=dry_run,
            outcome=status,
            error=error,
        )
        payload: Dict[str, Any] = {
            "status": status,
            "symbol": display_symbol,
            "side": side_text,
            "requested_cancel_count": len(targeted_ids),
            "cancelled_order_count": cancelled,
            "remaining_count": remaining,
            "remaining_ids": remaining_ids or [],
            "already_absent_count": 0 if status == "dry_run" else len(already_absent),
            "verified": verified,
            "verified_via": "/api/ccxt/myPendingOrders",
            "transaction_digest": digest,
            "verify_attempts": verify_attempts,
            "dry_run": dry_run,
        }
        if data_extra:
            payload.update(data_extra)
        if success:
            return make_success(
                operation="cancel_order_group",
                exchange=name,
                account=credentials.get("account", ""),
                data=payload,
                cancel_group=cancel,
            )
        return make_failure(
            operation="cancel_order_group",
            exchange=name,
            account=credentials.get("account", ""),
            code="CANCEL_VERIFICATION_PENDING" if status == "pending" else "CANCEL_UNVERIFIED",
            message=error or "Aftermath cancellation was not verified.",
            cancel_group=cancel,
            data=payload,
        )

    if not targeted_ids:
        return _result(
            cancelled=0, remaining=0, verified=True, status="no_open_orders",
            batch_count=0, success=True,
        )
    if not to_cancel and not dry_run:
        return _result(
            cancelled=0, remaining=0, verified=True, status="already_absent",
            batch_count=0, success=True,
        )

    def _payload_for(order_ids: Sequence[str]) -> Dict[str, Any]:
        return {
            "accountId": _resolve_cap_id(credentials),
            "chId": ch_id,
            "orderIds": [str(x) for x in order_ids],
            "deallocateFreeCollateral": False,
            "metadata": _build_metadata(credentials),
            "shouldAbortOnMissingId": False,
        }

    chunks = _cancel_id_chunks(to_cancel or targeted_ids if dry_run else to_cancel)
    if dry_run:
        preview_ids = chunks[0] if chunks else list(targeted_ids)
        build_payload = _payload_for(preview_ids)
        build_response = _post_json(credentials, _BUILD_ROUTES["cancelOrders"], build_payload)
        cancel = CanonicalCancelGroupResult(
            symbol=display_symbol,
            side=side_text,
            targeted_order_count=len(targeted_ids),
            cancelled_order_count=0,
            confirmed_absent_count=0,
            remaining_target_count=len(targeted_ids),
            verified=False,
            status="dry_run",
            batch_count=len(chunks),
            requested_cancel_count=len(targeted_ids),
            verified_cancel_count=0,
        )
        _log_cancel_group(
            credentials, symbol=display_symbol, side=side_text,
            targeted=len(targeted_ids), cancelled=0, remaining=len(targeted_ids),
            dry_run=True, outcome="dry_run",
        )
        return _dryrun_success(
            "cancel_orders",
            credentials,
            build_response,
            data={"build_path": _BUILD_ROUTES["cancelOrders"], "payload": _safe_payload(build_payload)},
            cancel_group=cancel,
        )

    batch_errors: List[str] = []
    unknown = False
    last_digest = ""
    for chunk in chunks:
        build_payload = _payload_for(chunk)
        try:
            submit = _sign_and_submit(credentials, "cancelOrders", build_payload)
        except Exception as exc:  # noqa: BLE001
            msg = _redact_credentials(str(exc), credentials)
            batch_errors.append(msg)
            lowered = msg.lower()
            if "timeout" in lowered or "timed out" in lowered:
                unknown = True
                break
            continue
        submit_response = submit.get("submit_response") if isinstance(submit, Mapping) else None
        if not _cancel_submit_accepted(submit_response):
            batch_errors.append("transaction_not_accepted")
            continue
        if isinstance(submit_response, Mapping):
            last_digest = str(submit_response.get("digest") or submit_response.get("txDigest") or "") or last_digest

    verify_unknown = False
    remaining_ids: List[str] = list(to_cancel)
    cancelled = 0
    remaining_count = len(to_cancel)
    verify_attempts = 0
    try:
        def _remaining_open(snapshot: Any) -> List[str]:
            rows = snapshot if isinstance(snapshot, Sequence) else []
            live_remaining: List[str] = []
            wanted = {oid for oid in to_cancel if oid}
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                oid = _normalize_order_id(row.get("id") or row.get("orderId"))
                if oid and oid in wanted:
                    live_remaining.append(oid)
            return live_remaining

        verify_attempts, _, remaining_ids = _poll_authoritative_state(
            lambda: _pending_orders_for_market(credentials, ch_id, strict=True),
            _remaining_open,
        )
        cancelled = len(to_cancel) - len(remaining_ids)
        remaining_count = len(remaining_ids)
    except Exception as exc:  # noqa: BLE001
        verify_unknown = True
        unknown = True
        batch_errors.append(_redact_credentials(str(exc), credentials))

    still_open = remaining_count
    verified = (not unknown) and (not verify_unknown) and (not batch_errors) and still_open == 0
    status = "submitted" if verified else ("pending" if not unknown else "unknown")
    return _result(
        cancelled=cancelled if not dry_run else 0,
        remaining=still_open,
        verified=verified,
        status=status,
        batch_count=len(chunks),
        success=verified,
        verify_attempts=verify_attempts,
        error=batch_errors[0] if batch_errors else "",
        digest=last_digest,
        remaining_ids=remaining_ids,
        data_extra={
            "build_path": _BUILD_ROUTES["cancelOrders"],
            "submit_path": _SUBMIT_ROUTES["cancelOrders"],
            "batch_errors": batch_errors,
        },
    )


def _close_position(credentials: Dict[str, str], request: Mapping[str, Any]) -> CanonicalResponse:
    """Reduce-only market close in the opposite direction of the current position."""
    req = dict(request)
    pos = _find_position(credentials, str(req.get("symbol") or ""), str(req.get("side") or ""))
    current_size = _decimal(pos.get("baseAssetAmount"), "0")
    market_id = str(pos.get("marketId") or "")
    if not req.get("volume"):
        req["volume"] = _display_decimal(abs(current_size))
    req["side"] = "sell" if current_size > 0 else "buy"
    req["order_type"] = "market"
    req["reduce_only"] = True
    response = _new_order(credentials, req)
    if response.success:
        if isinstance(response.data, Mapping) and response.data.get("dry_run"):
            return make_success(
                operation="close_position",
                exchange=name,
                account=credentials["account"],
                position_action=CanonicalPositionActionResult(
                    operation="close_position",
                    symbol=str(request.get("symbol") or ""),
                    verified=False,
                    status="dry_run",
                    message="reduce-only market close transaction built only",
                ),
                data=response.data,
            )
        submit_payload = response.data.get("submit") if isinstance(response.data, Mapping) else None
        submit_response = submit_payload.get("response") if isinstance(submit_payload, Mapping) else None
        transaction_digest, execution_status = _submission_digest_and_status(submit_response)
        if not transaction_digest and isinstance(response.data, Mapping):
            transaction_digest = str(response.data.get("digest") or response.data.get("txDigest") or "")
        if execution_status in {"failed", "failure", "error", "rejected", "aborted"}:
            return make_failure(
                operation="close_position",
                exchange=name,
                account=credentials["account"],
                code="CLOSE_EXECUTION_FAILED",
                message="reduce-only market close transaction failed before authoritative close confirmation",
                position_action=CanonicalPositionActionResult(
                    operation="close_position",
                    symbol=str(request.get("symbol") or ""),
                    verified=False,
                    status="failed",
                    message="reduce-only market close transaction failed",
                ),
                data={
                    **(dict(response.data) if isinstance(response.data, Mapping) else {}),
                    "transaction_digest": transaction_digest,
                    "execution_status": execution_status,
                    "verify_attempts": 0,
                    "remaining_size": _display_decimal(abs(current_size)),
                },
            )

        def _remaining_positions(snapshot: Any) -> List[str]:
            rows = snapshot.get("positions") if isinstance(snapshot, Mapping) else []
            remaining: List[str] = []
            for row in rows or []:
                if not isinstance(row, Mapping):
                    continue
                if market_id and str(row.get("marketId") or "") != market_id:
                    continue
                size = _decimal(row.get("baseAssetAmount"), "0")
                if size == 0:
                    continue
                remaining.append(_display_decimal(abs(size)))
            return remaining

        verify_attempts, _, remaining = _poll_authoritative_state(
            lambda: _account_positions(credentials),
            _remaining_positions,
        )
        verified = not remaining
        remaining_size = remaining[0] if remaining else "0"
        data = dict(response.data) if isinstance(response.data, Mapping) else {}
        data.update(
            {
                "transaction_digest": transaction_digest,
                "execution_status": execution_status,
                "verify_attempts": verify_attempts,
                "remaining_size": remaining_size,
            }
        )
        action = CanonicalPositionActionResult(
            operation="close_position",
            symbol=str(request.get("symbol") or ""),
            verified=verified,
            status="closed" if verified else "pending",
            message=(
                "reduce-only market close verified"
                if verified
                else "Transaction submitted — verification pending"
            ),
        )
        if verified:
            return make_success(
                operation="close_position",
                exchange=name,
                account=credentials["account"],
                position_action=action,
                data=data,
            )
        return make_failure(
            operation="close_position",
            exchange=name,
            account=credentials["account"],
            code="CLOSE_VERIFICATION_PENDING",
            message="Transaction submitted — verification pending",
            position_action=action,
            data=data,
        )
    return response


def _native_sl_tp_payload(
    credentials: Dict[str, str],
    *,
    market_id: str,
    position_side: str,
    size: Decimal,
    take_profit: Optional[Decimal],
    stop_loss: Optional[Decimal],
) -> Dict[str, Any]:
    """Build the request body for Aftermath's native SL/TP transaction route."""
    payload: Dict[str, Any] = {
        "accountId": _numeric_account_id(credentials),
        # ``accountCapId`` selects the wallet's OWN capability object
        # (``/api/ccxt/accounts`` -> type "capability") instead of the protocol
        # vault. Without it the returned kind references the protocol vault,
        # which is consensus-address-owned by Aftermath's authority, so the
        # fullnode rejects the transaction: "Object 0x9236ba93... is owned by
        # account address 0xe75db223..., but given owner/signer address is
        # 0x<agent wallet>". With it the kind references the capability object
        # the agent wallet actually owns and the transaction executes.
        "accountCapId": _resolve_cap_id(credentials),
        "walletAddress": credentials["address"],
        "marketId": market_id,
        # Aftermath encodes the position side as 0 = bid (long), 1 = ask (short).
        "positionSide": 1 if position_side == "short" else 0,
        # Native BigInt fields require a decimal string with a trailing "n".
        "size": f"{_native_size(size)}n",
        "triggerPriceType": 0,  # index price
    }
    if take_profit is not None:
        payload["takeProfitPrice"] = float(take_profit)
    if stop_loss is not None:
        payload["stopLossPrice"] = float(stop_loss)
    return payload


def _build_native_sl_tp(
    credentials: Dict[str, str],
    payload: Mapping[str, Any],
) -> Dict[str, Any]:
    """Ask Aftermath for the native SL/TP transaction kind."""
    response = _post_json(
        credentials,
        "/api/perpetuals/account/transactions/place-sl-tp-orders",
        dict(payload),
    )
    if not isinstance(response, Mapping):
        raise RuntimeError("Aftermath native SL/TP build returned a non-object response")
    tx_kind = str(response.get("txKind") or "").strip()
    if not tx_kind:
        raise RuntimeError("Aftermath native SL/TP build did not include a txKind")
    return {"tx_kind": tx_kind, "sponsor_signature": response.get("sponsorSignature")}


def _submit_native_sl_tp(
    credentials: Dict[str, str],
    tx_kind_b64: str,
    *,
    allow_submit: bool = True,
) -> Dict[str, Any]:
    """Sign and submit a native Aftermath transaction on Sui.

    Aftermath returns a bare ``TransactionKind``; there is no Aftermath
    endpoint that wraps or relays a signed native transaction, so the client
    assembles the Sui ``TransactionData`` locally (byte-identical to the
    official ``@mysten/sui`` SDK), signs the Sui intent digest with the
    existing Ed25519 signer, and submits through Sui GraphQL.

    ``allow_submit=False`` assembles and signs the transaction but NEVER sends
    it to the chain. Sui GraphQL exposes no dry-run/simulate mutation — the
    only mutation is ``executeTransaction``, which really executes — so
    callers that only want to validate the transaction must pass this flag.
    """
    try:
        kind_bytes = b64decode(tx_kind_b64, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"native txKind was not valid base64: {type(exc).__name__}") from exc
    if not kind_bytes:
        raise RuntimeError("native txKind was empty")

    sender = credentials["address"]
    epoch_info = _sui_epoch_info()
    gas_budget = _sui_gas_budget(sender)
    transaction_data = _assemble_balance_gas_transaction_data(
        kind_bytes,
        sender=sender,
        chain_b58=epoch_info["chain_identifier"],
        min_epoch=epoch_info["epoch"],
        max_epoch=epoch_info["epoch"] + 1,
        nonce=secrets.randbits(32),
        gas_price=SUI_GAS_PRICE,
        gas_budget=gas_budget,
    )
    digest = _sui_intent_digest(transaction_data)
    correlation_id = hashlib.sha256(tx_kind_b64.encode("utf-8")).hexdigest()
    try:
        signer = SuiSigner(credentials["private_key"])
    except SuiSigningError as exc:
        raise RuntimeError(f"failed to initialize Sui signer: {exc}") from exc
    signature = signer.serialized_user_signature(digest)
    if not allow_submit:
        # Assemble + sign only. NEVER reach the chain: the Sui GraphQL schema
        # exposes only `executeTransaction`, which really executes.
        _append_aftermath_write_log(
            {
                "operation": "native_sl_tp",
                "endpoint": "/api/perpetuals/account/transactions/place-sl-tp-orders",
                "correlation_id": correlation_id,
                "transaction_digest": b64encode(digest).decode(),
                "execution_status": "not_submitted",
                "effects_digest": "",
                "verification_result": "not_submitted",
                "request": {"allow_submit": False, "tx_kind": "[REDACTED]"},
                "response": {
                    "transaction_bytes_len": len(transaction_data),
                    "gas_budget": gas_budget,
                    "epoch": epoch_info["epoch"],
                },
            }
        )
        return {
            "epoch": epoch_info["epoch"],
            "gas_mode": "address_balance",
            "gas_budget": gas_budget,
            "signing_digest": b64encode(digest).decode(),
            "execution_status": "not_submitted",
            "effects_digest": "",
            "transaction_bytes": b64encode(transaction_data).decode(),
            "submitted": False,
        }
    result = _execute_sui_transaction(transaction_data, signature)
    effects = (result.get("executeTransaction") or {}).get("effects") or {}
    status = str(effects.get("status") or "")
    error = effects.get("executionError") or {}
    message = str(error.get("message") or "") if isinstance(error, Mapping) else ""
    _append_aftermath_write_log(
        {
            "operation": "native_sl_tp",
            "endpoint": "/sui/graphql/executeTransaction",
            "correlation_id": correlation_id,
            "transaction_digest": b64encode(digest).decode(),
            "execution_status": status,
            "effects_digest": str(effects.get("digest") or ""),
            "verification_result": "submitted",
            "request": {"allow_submit": True, "transaction_bytes_len": len(transaction_data)},
            "response": {
                "status": status,
                "effects_digest": str(effects.get("digest") or ""),
                "execution_error": message,
            },
        }
    )
    if status and status.upper() != "SUCCESS":
        raise RuntimeError(
            "native SL/TP transaction did not succeed "
            f"(status={status}{': ' + message if message else ''})"
        )
    return {
        "epoch": epoch_info["epoch"],
        "gas_mode": "address_balance",
        "gas_budget": gas_budget,
        "signing_digest": b64encode(digest).decode(),
        "execution_status": status,
        "effects_digest": str(effects.get("digest") or ""),
        "transaction_bytes": b64encode(transaction_data).decode(),
        "submitted": True,
    }


def _build_native_edit_stop_orders(
    credentials: Dict[str, str],
    stop_orders: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Ask Aftermath for the native edit-stop-orders transaction kind.

    ``edit-stop-orders`` replaces the on-chain details of EXISTING stop
    order tickets. Each ticket's ``slTp`` payload carries ``takeProfitPrice``
    and ``stopLossPrice`` independently, so a single protection type can be
    cleared by sending ``null`` for that field while the other is preserved.

    Aftermath rejects an edit where BOTH prices are missing
    ("both stop_loss_price and take_profit_price are missing"), so a ticket
    that would end up with no protection at all must be CANCELLED instead.
    """
    rows = [dict(row) for row in stop_orders if isinstance(row, Mapping)]
    if not rows:
        raise ValueError("edit_stop_orders requires at least one stop order")
    response = _post_json(
        credentials,
        "/api/perpetuals/account/transactions/edit-stop-orders",
        {
            "accountId": _numeric_account_id(credentials),
            "accountCapId": _resolve_cap_id(credentials),
            "walletAddress": credentials["address"],
            "stopOrders": rows,
        },
    )
    if not isinstance(response, Mapping):
        raise RuntimeError("Aftermath native edit-stop-orders returned a non-object response")
    tx_kind = str(response.get("txKind") or "").strip()
    if not tx_kind:
        raise RuntimeError("Aftermath native edit-stop-orders did not include a txKind")
    return {"tx_kind": tx_kind}


def _native_stop_order_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    market_id: str,
    position_side: str,
) -> List[Dict[str, Any]]:
    """The native stop-order tickets that protect this position.

    Only active tickets on the market, on the closing side of the position,
    with an ``slTp`` payload qualify. Ordinary limit orders never appear
    here: they are not stop-order tickets at all.
    """
    closing_side = 1 if position_side == "long" else 0
    selected: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("marketId") or "") != market_id:
            continue
        state = row.get("orderState")
        if not isinstance(state, Mapping) or "active" not in state:
            continue
        try:
            side = int(row.get("side"))
        except (TypeError, ValueError):
            continue
        if side != closing_side:
            continue
        details = row.get("slTp")
        if not isinstance(details, Mapping):
            continue
        selected.append(dict(row))
    return sorted(selected, key=lambda row: str(row.get("objectId") or ""))


def _stop_order_protection(row: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """The (take-profit, stop-loss) prices carried by one native ticket."""
    details = row.get("slTp")
    if not isinstance(details, Mapping):
        return (None, None)
    tp = details.get("takeProfitPrice")
    sl = details.get("stopLossPrice")
    return (
        _display_decimal(_decimal(tp)) if tp is not None else None,
        _display_decimal(_decimal(sl)) if sl is not None else None,
    )


def _protection_field_for(operation: str) -> str:
    """The ``slTp`` field that carries the protection this operation owns."""
    return "takeProfitPrice" if operation == "set_tp" else "stopLossPrice"


def _build_native_cancel_stop_orders(
    credentials: Dict[str, str],
    stop_order_ids: Sequence[str],
) -> Dict[str, Any]:
    """Ask Aftermath for the native cancel-stop-orders transaction kind."""
    ids = [str(value).strip() for value in stop_order_ids if str(value).strip()]
    if not ids:
        raise ValueError("cancel_stop_orders requires at least one stop order id")
    response = _post_json(
        credentials,
        "/api/perpetuals/account/transactions/cancel-stop-orders",
        {
            "accountId": _numeric_account_id(credentials),
            # Same reason as place-sl-tp-orders: the capability object is the one
            # the agent wallet owns, so the fullnode accepts the signer.
            "accountCapId": _resolve_cap_id(credentials),
            "walletAddress": credentials["address"],
            "stopOrderIds": ids,
        },
    )
    if not isinstance(response, Mapping):
        raise RuntimeError("Aftermath native cancel-stop-orders returned a non-object response")
    tx_kind = str(response.get("txKind") or "").strip()
    if not tx_kind:
        raise RuntimeError("Aftermath native cancel-stop-orders did not include a txKind")
    return {"tx_kind": tx_kind}


def _cancel_native_stop_orders(
    credentials: Dict[str, str],
    request: Mapping[str, Any],
) -> CanonicalResponse:
    """Cancel native SL/TP stop orders on Aftermath.

    Only native on-chain stop orders (the rows reported by
    ``/api/perpetuals/account/stop-order-datas``) are targeted; ordinary
    limit orders are never touched by this operation.
    """
    symbol = str(request.get("symbol") or "").strip()
    pos = _find_position(credentials, symbol, str(request.get("side") or ""))
    market_id = str(pos.get("marketId") or "")
    if not market_id:
        market = _find_market(credentials, symbol)
        market_id = _ch_id(market) or _market_id(market)
    before = _stop_orders_for_markets(credentials, [market_id], strict=True)
    target_ids = [
        str(row.get("objectId") or "")
        for row in before
        if isinstance(row, Mapping) and str(row.get("objectId") or "")
    ]
    dry_run = _is_dry_run(request)
    side_text = _side_text(request.get("side")) if request.get("side") else ""
    if not target_ids:
        cancel = CanonicalCancelGroupResult(
            symbol=symbol,
            side=side_text,
            targeted_order_count=0,
            cancelled_order_count=0,
            confirmed_absent_count=0,
            remaining_target_count=0,
            verified=True,
            partial=False,
            status="already_absent",
            batch_count=0,
            requested_cancel_count=0,
            verified_cancel_count=0,
        )
        return CanonicalResponse(
            success=True,
            operation="cancel_stop_orders",
            exchange=name,
            account=credentials["account"],
            cancel_group=cancel,
            data={
                "status": "already_absent",
                "symbol": symbol,
                "requested_cancel_count": 0,
                "cancelled_order_count": 0,
                "remaining_count": 0,
                "verified": True,
                "verified_via": "/api/perpetuals/account/stop-order-datas",
                "dry_run": dry_run,
            },
        )
    if dry_run:
        cancel = CanonicalCancelGroupResult(
            symbol=symbol,
            side=side_text,
            targeted_order_count=len(target_ids),
            cancelled_order_count=0,
            confirmed_absent_count=0,
            remaining_target_count=len(target_ids),
            verified=False,
            partial=False,
            status="dry_run",
            batch_count=0,
            requested_cancel_count=len(target_ids),
            verified_cancel_count=0,
        )
        return CanonicalResponse(
            success=True,
            operation="cancel_stop_orders",
            exchange=name,
            account=credentials["account"],
            cancel_group=cancel,
            data={
                "status": "dry_run",
                "symbol": symbol,
                "requested_cancel_count": len(target_ids),
                "cancelled_order_count": 0,
                "remaining_count": len(target_ids),
                "verified": False,
                "verified_via": "/api/perpetuals/account/stop-order-datas",
                "dry_run": True,
                "target_stop_order_ids": target_ids,
                "build_path": "/api/perpetuals/account/transactions/cancel-stop-orders",
            },
        )
    build = _build_native_cancel_stop_orders(credentials, target_ids)
    submit = _submit_native_sl_tp(credentials, build["tx_kind"])
    after = _stop_orders_for_markets(credentials, [market_id], strict=True)
    remaining_ids = [
        str(row.get("objectId") or "")
        for row in after
        if isinstance(row, Mapping)
        and str(row.get("objectId") or "") in set(target_ids)
    ]
    cancelled = len(target_ids) - len(remaining_ids)
    verified = not remaining_ids
    cancel = CanonicalCancelGroupResult(
        symbol=symbol,
        side=side_text,
        targeted_order_count=len(target_ids),
        cancelled_order_count=cancelled,
        confirmed_absent_count=cancelled,
        remaining_target_count=len(remaining_ids),
        verified=verified,
        partial=bool(remaining_ids) and cancelled > 0,
        status="cancelled" if verified else "partial",
        batch_count=1,
        requested_cancel_count=len(target_ids),
        verified_cancel_count=cancelled if verified else 0,
    )
    return CanonicalResponse(
        success=verified,
        operation="cancel_stop_orders",
        exchange=name,
        account=credentials["account"],
        cancel_group=cancel,
        data={
            "status": "cancelled" if verified else "partial",
            "symbol": symbol,
            "requested_cancel_count": len(target_ids),
            "cancelled_order_count": cancelled,
            "remaining_count": len(remaining_ids),
            "remaining_ids": remaining_ids,
            "verified": verified,
            "verified_via": "/api/perpetuals/account/stop-order-datas",
            "dry_run": False,
            "transaction_digest": str(submit.get("effects_digest") or ""),
            "build_path": "/api/perpetuals/account/transactions/cancel-stop-orders",
        },
    )


def _remove_native_protection(
    credentials: Dict[str, str],
    request: Mapping[str, Any],
    operation: str,
) -> CanonicalResponse:
    """Remove ONE protection type (TP or SL) from a position's native ticket.

    ``price == 0`` is the wizard's "remove this protection" intent, the same
    contract the other agents use. Zero must never be sent to
    ``place-sl-tp-orders``: the native route rejects it ("take_profit_price
    must be positive and finite, got 0").

    A native ticket carries ``takeProfitPrice`` and ``stopLossPrice``
    independently, so the requested type is cleared with
    ``edit-stop-orders`` (send ``null`` for that field only) and the
    opposite protection is preserved on the SAME ticket. When the ticket
    would be left with NO protection at all, Aftermath rejects the edit
    ("both stop_loss_price and take_profit_price are missing") and the
    ticket is cancelled instead.

    Cancellation is verified with a FRESH authoritative read of
    ``stop-order-datas``; a submitted transaction is never reported as
    success on its own.
    """
    symbol = str(request.get("symbol") or "").strip()
    pos = _find_position(credentials, symbol, str(request.get("side") or ""))
    market_id = str(pos.get("marketId") or "")
    if not market_id:
        market = _find_market(credentials, symbol)
        market_id = _ch_id(market) or _market_id(market)
    position_side = _position_side(_decimal(pos.get("baseAssetAmount"), "0"))
    field = _protection_field_for(operation)
    other_field = "stopLossPrice" if field == "takeProfitPrice" else "takeProfitPrice"
    label = "TP" if field == "takeProfitPrice" else "SL"

    rows = _stop_orders_for_markets(credentials, [market_id], strict=True)
    tickets = _native_stop_order_rows(
        rows, market_id=market_id, position_side=position_side,
    )
    # Only tickets that actually carry the requested protection are targets.
    targets = []
    for ticket in tickets:
        details = ticket.get("slTp")
        if not isinstance(details, Mapping):
            continue
        if details.get(field) is not None:
            targets.append(ticket)

    action_base: Dict[str, Any] = {
        "operation": operation,
        "symbol": symbol,
        "price": "0",
        "current_side": position_side,
        "current_size": _display_decimal(abs(_decimal(pos.get("baseAssetAmount"), "0"))),
    }
    base_data: Dict[str, Any] = {
        "operation": operation,
        "symbol": symbol,
        "removal_target": label,
        "verified_via": "/api/perpetuals/account/stop-order-datas",
        "matched_object_ids": [str(row.get("objectId") or "") for row in targets],
    }

    if not targets:
        # Nothing to remove: report "already removed" rather than a failure.
        action = CanonicalPositionActionResult(
            **action_base, verified=True, status="already_absent",
        )
        return make_success(
            operation=operation,
            exchange=name,
            account=credentials["account"],
            data={**base_data, "status": "already_absent", "removed": False},
            position_action=action,
        )

    dry_run = _is_dry_run(request)
    # Split targets: a ticket that keeps the OTHER protection can be edited
    # in place; a ticket that would lose its only protection must be
    # cancelled outright.
    editable: List[Dict[str, Any]] = []
    cancel_ids: List[str] = []
    for ticket in targets:
        details = ticket.get("slTp")
        other_value = details.get(other_field) if isinstance(details, Mapping) else None
        if other_value is None:
            cancel_ids.append(str(ticket.get("objectId") or ""))
        else:
            edited = dict(ticket)
            edited_details = dict(details)
            edited_details[field] = None
            edited["slTp"] = edited_details
            editable.append(edited)

    if dry_run:
        action = CanonicalPositionActionResult(
            **action_base, verified=False, status="dry_run",
        )
        return _dryrun_success(
            operation,
            credentials,
            {"tx_kind": ""},
            data={
                **base_data,
                "status": "dry_run",
                "dry_run": True,
                "edit_object_ids": [str(row.get("objectId") or "") for row in editable],
                "cancel_object_ids": cancel_ids,
                "build_paths": [
                    "/api/perpetuals/account/transactions/edit-stop-orders",
                    "/api/perpetuals/account/transactions/cancel-stop-orders",
                ],
            },
            position_action=action,
        )

    tx_digest = ""
    if editable:
        build = _build_native_edit_stop_orders(credentials, editable)
        submit = _submit_native_sl_tp(credentials, build["tx_kind"])
        tx_digest = str(submit.get("effects_digest") or "")
    if cancel_ids:
        build = _build_native_cancel_stop_orders(credentials, cancel_ids)
        submit = _submit_native_sl_tp(credentials, build["tx_kind"])
        tx_digest = tx_digest or str(submit.get("effects_digest") or "")

    # Authoritative verification: re-read the native stop-order state.
    #
    # The Aftermath stop-order index is served from a node that lags the
    # consensus commit by a short while, so the FIRST read after a successful
    # submit can still show the cancelled ticket. A single stale read must not
    # be reported as a failure: retry a few times, and only report
    # "unverified" when every read still shows the protection.
    after_tickets: List[Dict[str, Any]] = []
    remaining: List[str] = []
    attempts = 0
    for attempts in range(1, _REMOVAL_VERIFY_ATTEMPTS + 1):
        after = _stop_orders_for_markets(credentials, [market_id], strict=True)
        after_tickets = _native_stop_order_rows(
            after, market_id=market_id, position_side=position_side,
        )
        remaining = []
        for ticket in after_tickets:
            details = ticket.get("slTp")
            if isinstance(details, Mapping) and details.get(field) is not None:
                remaining.append(str(ticket.get("objectId") or ""))
        if not remaining:
            break
        if attempts < _REMOVAL_VERIFY_ATTEMPTS:
            time.sleep(_REMOVAL_VERIFY_DELAY_SECONDS)
    verified = not remaining

    action = CanonicalPositionActionResult(
        **action_base,
        verified=verified,
        status="cancelled" if verified else "unverified",
    )
    data = {
        **base_data,
        "status": "cancelled" if verified else "unverified",
        "removed": verified,
        "verified": verified,
        "remaining_object_ids": remaining,
        "verify_attempts": attempts,
        "edit_object_ids": [str(row.get("objectId") or "") for row in editable],
        "cancel_object_ids": cancel_ids,
        "transaction_digest": tx_digest,
        "build_paths": [
            "/api/perpetuals/account/transactions/edit-stop-orders",
            "/api/perpetuals/account/transactions/cancel-stop-orders",
        ],
    }
    if not verified:
        return make_failure(
            operation=operation,
            exchange=name,
            account=credentials["account"],
            code=f"{operation.upper()}_REMOVAL_UNVERIFIED",
            message=(
                f"Native {label} removal was submitted for {symbol}, but a fresh "
                f"read of stop-order state still shows {label} protection on "
                f"{len(remaining)} ticket(s)."
            ),
            position_action=action,
            data=data,
        )
    return make_success(
        operation=operation,
        exchange=name,
        account=credentials["account"],
        data=data,
        position_action=action,
    )


def _set_tp_sl(credentials: Dict[str, str], request: Mapping[str, Any], operation: str) -> CanonicalResponse:
    """Set a native take-profit / stop-loss for an open position.

    Aftermath's CCXT layer exposes no SL/TP order type, so the protective
    order is created through the native route
    ``/api/perpetuals/account/transactions/place-sl-tp-orders``. That route
    returns a bare Sui ``TransactionKind``; the client wraps it into a full
    transaction, signs it and submits it (see ``_submit_native_sl_tp``).

    Verification is authoritative: the agent re-reads the signed native
    stop-order source (``/api/perpetuals/account/stop-order-datas``) and only
    reports success when a NEW active SL/TP object for this market, on the
    closing side, with the requested trigger price, is present. Ordinary
    limit orders are never treated as a TP.
    """
    symbol = str(request.get("symbol") or "").strip()
    pos = _find_position(credentials, symbol, str(request.get("side") or ""))
    market_id = str(pos.get("marketId") or "")
    if not market_id:
        market = _find_market(credentials, symbol)
        market_id = _ch_id(market) or _market_id(market)
    size = abs(_decimal(pos.get("baseAssetAmount"), "0"))
    if size == 0:
        raise ValueError("matching position has zero size")
    price = request.get("price") or request.get("tp") or request.get("sl")
    if price is None:
        raise ValueError(f"{operation} requires price")
    current_side = _position_side(_decimal(pos.get("baseAssetAmount"), "0"))
    requested_price = _decimal(price)

    # ``price == 0`` is the wizard's "remove this protection" intent (the same
    # contract the other agents use). Zero must never reach
    # ``place-sl-tp-orders``: the native route rejects it with "take_profit_
    # price must be positive and finite, got 0". Route it to the native
    # removal path instead.
    if requested_price == 0:
        return _remove_native_protection(credentials, request, operation)

    build_payload = _native_sl_tp_payload(
        credentials,
        market_id=market_id,
        position_side=current_side,
        size=size,
        take_profit=requested_price if operation == "set_tp" else None,
        stop_loss=requested_price if operation == "set_sl" else None,
    )
    action_base: Dict[str, Any] = {
        "operation": operation,
        "symbol": symbol,
        "price": str(price),
        "current_side": current_side,
        "current_size": _display_decimal(size),
    }
    if _is_dry_run(request):
        build = _build_native_sl_tp(credentials, build_payload)
        action = CanonicalPositionActionResult(
            **action_base,
            verified=False,
            status="dry_run",
        )
        return _dryrun_success(
            operation,
            credentials,
            {"tx_kind": build["tx_kind"]},
            data={
                "build_path": "/api/perpetuals/account/transactions/place-sl-tp-orders",
                "payload": _safe_payload(build_payload),
            },
            position_action=action,
        )

    before = _stop_orders_for_markets(credentials, [market_id], strict=True)
    previous_ids = {
        str(row.get("objectId") or "")
        for row in before
        if isinstance(row, Mapping)
    }
    build = _build_native_sl_tp(credentials, build_payload)
    correlation_id = hashlib.sha256(build["tx_kind"].encode("utf-8")).hexdigest()
    submit = _submit_native_sl_tp(credentials, build["tx_kind"])
    transaction_digest = str(submit.get("effects_digest") or "")
    execution_status = str(submit.get("execution_status") or "").strip().lower()
    if execution_status in {"failed", "failure", "error", "rejected", "aborted"}:
        action = CanonicalPositionActionResult(
            **action_base,
            verified=False,
            status="failed",
        )
        return make_failure(
            operation=operation,
            exchange=name,
            account=credentials["account"],
            code=f"{operation.upper()}_EXECUTION_FAILED",
            message="Native SL/TP transaction failed before authoritative verification",
            position_action=action,
            data={
                "build_path": "/api/perpetuals/account/transactions/place-sl-tp-orders",
                "payload": _safe_payload(build_payload),
                "operation": operation,
                "verified_via": "/api/perpetuals/account/stop-order-datas",
                "matched_object_ids": [],
                "execution_status": execution_status,
                "transaction_digest": transaction_digest,
                "verify_attempts": 0,
            },
        )

    closing_side = 1 if current_side == "long" else 0

    def _matching_tickets(snapshot: Any) -> List[str]:
        rows = snapshot if isinstance(snapshot, Sequence) else []
        matching: List[str] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            object_id = str(row.get("objectId") or "")
            if not object_id or object_id in previous_ids:
                continue
            if str(row.get("marketId") or "") != market_id:
                continue
            state = row.get("orderState")
            if not isinstance(state, Mapping) or "active" not in state:
                continue
            side_value = row.get("side")
            if side_value is None:
                continue
            try:
                side = int(side_value)
            except (TypeError, ValueError):
                continue
            if side != closing_side:
                continue
            details = row.get("slTp")
            if not isinstance(details, Mapping):
                continue
            field = "takeProfitPrice" if operation == "set_tp" else "stopLossPrice"
            value = details.get(field)
            if value is None:
                continue
            if _decimal(value) != requested_price:
                continue
            matching.append(object_id)
        return matching

    after_snapshot: Any = []
    matching: List[str] = []
    verify_attempts = 0
    for verify_attempts in range(1, _REMOVAL_VERIFY_ATTEMPTS + 1):
        after_snapshot = _stop_orders_for_markets(credentials, [market_id], strict=True)
        matching = _matching_tickets(after_snapshot)
        if matching:
            break
        if verify_attempts < _REMOVAL_VERIFY_ATTEMPTS:
            time.sleep(_REMOVAL_VERIFY_DELAY_SECONDS * verify_attempts)
    action = CanonicalPositionActionResult(
        **action_base,
        verified=bool(matching),
        status="submitted" if matching else "pending",
    )
    verification_data: Dict[str, Any] = {
        "build_path": "/api/perpetuals/account/transactions/place-sl-tp-orders",
        "payload": _safe_payload(build_payload),
        "operation": operation,
        "verified_via": "/api/perpetuals/account/stop-order-datas",
        "matched_object_ids": matching,
        "execution_status": execution_status,
        "transaction_digest": transaction_digest,
        "verify_attempts": verify_attempts,
        "correlation_id": correlation_id,
        "verification_result": "pending" if not matching else "passed",
        "remaining_object_ids": matching if matching else [
            str(row.get("objectId") or "")
            for row in (after_snapshot if isinstance(after_snapshot, Sequence) else [])
            if isinstance(row, Mapping)
            and str(row.get("objectId") or "") not in previous_ids
        ],
    }
    _append_aftermath_write_log(
        {
            "operation": operation,
            "endpoint": "/api/perpetuals/account/transactions/place-sl-tp-orders",
            "correlation_id": correlation_id,
            "transaction_digest": transaction_digest,
            "execution_status": execution_status,
            "effects_digest": transaction_digest,
            "verification_result": verification_data["verification_result"],
            "request": {"build_path": verification_data["build_path"], "verify_attempts": verify_attempts},
            "response": _sanitize_write_log_value(verification_data),
        }
    )
    if not matching:
        return make_failure(
            operation=operation,
            exchange=name,
            account=credentials["account"],
            code=f"{operation.upper()}_VERIFICATION_PENDING",
            message="Transaction submitted — verification pending",
            position_action=action,
            data=verification_data,
        )
    return make_success(
        operation=operation,
        exchange=name,
        account=credentials["account"],
        data=verification_data,
        position_action=action,
    )


def _set_leverage(credentials: Dict[str, str], request: Mapping[str, Any]) -> CanonicalResponse:
    symbol = str(request.get("symbol") or "").strip()
    market = _find_market(credentials, symbol) if symbol else {"chId": str(request.get("ch_id") or request.get("marketId") or "")}
    leverage = request.get("leverage")
    if leverage is None:
        raise ValueError("set_leverage requires leverage")
    ch_id = _ch_id(market)
    if not ch_id:
        raise ValueError("set_leverage requires a resolvable market ch_id")
    build_payload: Dict[str, Any] = {
        "accountId": _resolve_cap_id(credentials),
        "chId": ch_id,
        "leverage": float(leverage),
        "metadata": _build_metadata(credentials),
    }
    if _is_dry_run(request):
        build_response = _post_json(credentials, _BUILD_ROUTES["setLeverage"], build_payload)
        return _dryrun_success(
            "set_leverage",
            credentials,
            build_response,
            data={"build_path": _BUILD_ROUTES["setLeverage"], "payload": _safe_payload(build_payload)},
        )
    submit = _sign_and_submit(credentials, "setLeverage", build_payload)
    return _live_success(
        "set_leverage",
        credentials,
        submit,
        data={"build_path": _BUILD_ROUTES["setLeverage"], "payload": _safe_payload(build_payload), "operation": "set_leverage"},
    )


def _safe_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    data = dict(payload)
    if "walletAddress" in data:
        data["walletAddress"] = str(data["walletAddress"])[:8] + "…"
    return data


def _list_instruments(credentials: Dict[str, str]) -> CanonicalResponse:
    rows = []
    for row in _all_markets(credentials):
        mid = _market_id(row)
        sym = _market_symbol(row)
        rows.append({"symbol": sym, "native_symbol": mid, "display_name": sym, "market_type": "perp", "price_increment": _price_increment(row), "size_increment": _size_increment(row), "minimum_size": _size_increment(row), "minimum_notional": _market_params(row).get("minOrderUsdValue")})
    return make_success("list_instruments", name, credentials["account"], data={"instruments": rows})


def _resolve_instrument(credentials: Dict[str, str], request: Mapping[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or request.get("query") or "").strip()
    market = _find_market(credentials, requested)
    mid = _market_id(market) or requested
    sym = _market_symbol(market)
    return make_success(
        "resolve_instrument",
        name,
        credentials["account"],
        instrument=CanonicalInstrument(
            requested_symbol=requested,
            symbol=sym,
            display_name=sym,
            price_increment=_price_increment(market),
            size_increment=_size_increment(market),
            minimum_size=_size_increment(market),
        ),
        data={"symbol": sym, "market_id": mid, "native_symbol": mid, "market_type": "perp", "price_increment": _price_increment(market), "size_increment": _size_increment(market), "minimum_notional": _market_params(market).get("minOrderUsdValue")},
    )


def _price_from_market_prices(prices: Any, market_id: str) -> Optional[str]:
    rows: List[Mapping[str, Any]] = []
    if isinstance(prices, Mapping):
        for key in ("marketsPrices", "prices", "markets", "data"):
            value = prices.get(key)
            if isinstance(value, list):
                rows.extend(row for row in value if isinstance(row, Mapping))
            elif isinstance(value, Mapping):
                nested = value.get(market_id) if market_id else None
                if isinstance(nested, Mapping):
                    rows.append(nested)
                rows.extend(row for row in value.values() if isinstance(row, Mapping))
        if not rows:
            rows.append(prices)
    for row in rows:
        if market_id and str(row.get("marketId") or row.get("id") or market_id) not in {market_id, ""}:
            continue
        for key in ("markPrice", "midPrice", "price", "basePrice", "oraclePrice", "lastExternalPrice"):
            value = row.get(key)
            if value is None or str(value).strip() == "":
                continue
            try:
                return _display_decimal(value)
            except Exception:
                continue
    return None


def _market_price(credentials: Dict[str, str], request: Mapping[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or request.get("query") or "").strip()
    market = _find_market(credentials, requested)
    mid = _market_id(market) or requested
    prices = _market_prices(credentials, [mid])
    raw_price = _price_from_market_prices(prices, mid)
    display_price = _display_price(raw_price, market) if raw_price is not None else None
    sym = _market_symbol(market)
    return make_success(
        "market_price",
        name,
        credentials["account"],
        market_price=CanonicalMarketPrice(
            requested_symbol=requested,
            market=sym,
            price=display_price,
            mark_price=display_price,
            last_external_price=display_price,
        ),
        data={"symbol": sym, "market_id": mid, "price": display_price, "mark_price": display_price, "raw_mark_price": raw_price, "price_increment": _price_increment(market), "size_increment": _size_increment(market)},
    )


def _flatten_values(obj: Any):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from _flatten_values(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _flatten_values(v)
    else:
        yield obj


def execute(request: Dict[str, Any]) -> CanonicalResponse:
    operation = str((request or {}).get("operation") or "").strip()
    account = str((request or {}).get("account") or "").strip()
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(operation=operation, exchange=name, account=account, code="UNKNOWN_ACCOUNT", message=f"Aftermath account '{account}' is not configured.")
    try:
        if operation == "balance":
            return _balance(credentials)
        if operation == "ladder_capacity":
            return _ladder_capacity_operation(credentials, request)
        if operation in {"positions_orders", "positions_management"}:
            return _positions_orders(credentials, operation)
        if operation == "new_order":
            return _new_order(credentials, request)
        if operation == "ladder":
            return _ladder(credentials, request)
        if operation in {"cancel_orders", "cancel_order_group"}:
            return _cancel_orders(credentials, request)
        if operation == "close_position":
            return _close_position(credentials, request)
        if operation == "set_tp":
            return _set_tp_sl(credentials, request, "set_tp")
        if operation == "set_sl":
            return _set_tp_sl(credentials, request, "set_sl")
        if operation == "cancel_stop_orders":
            return _cancel_native_stop_orders(credentials, request)
        if operation == "set_leverage":
            return _set_leverage(credentials, request)
        if operation == "list_instruments":
            return _list_instruments(credentials)
        if operation == "resolve_instrument":
            return _resolve_instrument(credentials, request)
        if operation == "market_price":
            return _market_price(credentials, request)
        return make_failure(operation=operation, exchange=name, account=credentials["account"], code="NOT_IMPLEMENTED", message=f"Aftermath operation '{operation}' is not implemented.")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Aftermath %s failed for %s: %s", operation, credentials["account"], _redact_credentials(str(exc), credentials))
        return make_failure(operation=operation, exchange=name, account=credentials["account"], code=f"{(operation or 'REQUEST').upper()}_FAILED", message=_redact_credentials(str(exc), credentials))


__all__ = ["name", "list_accounts", "capabilities", "execute"]
