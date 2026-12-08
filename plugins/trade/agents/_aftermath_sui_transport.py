"""Aftermath signed-transaction helpers: digests, persistence, Sui GraphQL.

This module does not place live orders. ``sui_direct`` execution is invoked
only by the Aftermath agent when that transport is selected. Persistence
writes under a 0700 directory with 0600 files and never logs bytes or
signatures.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from base64 import b64decode, b64encode
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_RETRY_AFTER_UNTIL: Dict[str, float] = {}


def _b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, rem = divmod(n, 58)
        out = _B58_ALPHABET[rem] + out
    pad = 0
    for byte in data:
        if byte == 0:
            pad += 1
        else:
            break
    return (_B58_ALPHABET[0] * pad) + (out or _B58_ALPHABET[0])


def sui_intent_signing_digest(transaction_data: bytes) -> bytes:
    """Official Sui *signing* digest: blake2b-256(intent(0,0,0) || bcs(TransactionData)).

    This is what the wallet signs. It is NOT the on-chain transaction digest.
    Validated against the intent-signing scheme used by @mysten/sui
    (intent version=0, app=0 TransactionData, scope=0).
    """
    return hashlib.blake2b(bytes((0, 0, 0)) + transaction_data, digest_size=32).digest()


def sui_transaction_digest_bytes(transaction_data: bytes) -> bytes:
    """Official on-chain transaction digest bytes.

    Mysten ``hashTypedData('TransactionData', bcs)`` / Sui GraphQL
    ``simulateTransaction.effects.transactionDigest``:
    blake2b-256( ASCII('TransactionData::') || bcs(TransactionData) ).
    Distinct from the intent signing digest (intent 0,0,0 || bcs).
    """
    return hashlib.blake2b(b"TransactionData::" + transaction_data, digest_size=32).digest()


def sui_transaction_digest_b58(transaction_data: bytes) -> str:
    """Canonical Sui transaction digest (Base58). Distinct from the signing digest."""
    return _b58encode(sui_transaction_digest_bytes(transaction_data))


def signing_digest_b58(transaction_data: bytes) -> str:
    return _b58encode(sui_intent_signing_digest(transaction_data))


def parse_retry_after_seconds(error_text: str) -> Optional[float]:
    match = re.search(r"retry-after[:\s]+(\d+(?:\.\d+)?)", error_text or "", flags=re.I)
    if not match:
        return None
    try:
        return max(0.0, float(match.group(1)))
    except ValueError:
        return None


def note_retry_after(endpoint: str, error_text: str) -> Optional[float]:
    seconds = parse_retry_after_seconds(error_text)
    if seconds is None:
        return None
    _RETRY_AFTER_UNTIL[endpoint] = time.monotonic() + seconds
    return seconds


def honor_retry_after(endpoint: str, sleeper=None) -> float:
    if sleeper is None:
        sleeper = time.sleep
    deadline = _RETRY_AFTER_UNTIL.get(endpoint) or 0.0
    wait = deadline - time.monotonic()
    if wait > 0:
        sleeper(wait)
        return wait
    return 0.0


def clear_retry_after(endpoint: Optional[str] = None) -> None:
    if endpoint is None:
        _RETRY_AFTER_UNTIL.clear()
        return
    _RETRY_AFTER_UNTIL.pop(endpoint, None)


def order_ids_from_live(live: Sequence[Mapping[str, Any]]) -> set[str]:
    ids: set[str] = set()
    for order in live:
        oid = str(order.get("id") or order.get("orderId") or "").strip()
        if oid:
            ids.add(oid)
    return ids


def filter_new_live_orders(
    live: Sequence[Mapping[str, Any]],
    preexisting_ids: Sequence[str] | set[str],
) -> list[Dict[str, Any]]:
    known = {str(x) for x in preexisting_ids}
    out: list[Dict[str, Any]] = []
    for order in live:
        oid = str(order.get("id") or order.get("orderId") or "").strip()
        if oid and oid not in known:
            out.append(dict(order))
    return out


def signed_tx_dir() -> Path:
    override = os.environ.get("AFTERMATH_SIGNED_TX_DIR")
    if override:
        path = Path(override)
    else:
        home = os.environ.get("HERMES_HOME") or "/root/.hermes"
        path = Path(home) / "cache" / "aftermath" / "signed-tx"
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def persist_signed_transaction(record: Mapping[str, Any]) -> Path:
    """Write signed bytes with 0600 perms. Caller must not log the path contents."""
    digest = str(record.get("transaction_digest") or "").strip()
    execution_id = str(record.get("execution_id") or "unscoped").strip() or "unscoped"
    if not digest:
        raise ValueError("transaction_digest is required to persist a signed transaction")
    folder = signed_tx_dir() / re.sub(r"[^a-zA-Z0-9._-]", "_", execution_id)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    path = folder / f"{re.sub(r'[^a-zA-Z0-9._-]', '_', digest)}.json"
    payload = dict(record)
    payload["utc_timestamp"] = datetime.now(timezone.utc).isoformat()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)
    return path


def load_signed_transaction(execution_id: str, transaction_digest: str) -> Optional[Dict[str, Any]]:
    folder = signed_tx_dir() / re.sub(r"[^a-zA-Z0-9._-]", "_", execution_id)
    path = folder / f"{re.sub(r'[^a-zA-Z0-9._-]', '_', transaction_digest)}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def decode_transaction_bytes(transaction_bytes_b64: str) -> bytes:
    raw = b64decode(transaction_bytes_b64, validate=False)
    if not raw:
        raise ValueError("transactionBytes were empty")
    return raw


def artifact_public_fields(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Safe diagnostic view: never includes bytes, signatures, or keys."""
    return {
        "execution_id": record.get("execution_id"),
        "child_indices": record.get("child_indices"),
        "client_order_ids": record.get("client_order_ids"),
        "transaction_digest": record.get("transaction_digest"),
        "signing_digest": record.get("signing_digest"),
        "sender": record.get("sender"),
        "gas_owner": record.get("gas_owner"),
        "sponsor_present": bool(record.get("sponsor_signature")),
        "transaction_bytes_len": len(b64decode(str(record.get("transaction_bytes") or ""), validate=False)),
        "signatures_count": len(record.get("signatures") or []),
        "transport": record.get("transport"),
    }


def submission_transport() -> str:
    raw = str(os.environ.get("AFTERMATH_SUBMISSION_TRANSPORT") or "").strip().lower()
    if raw in {"sui_direct", "aftermath_api"}:
        return raw
    return "aftermath_api"


AFTERMATH_SUI_DIRECT_MAX_ORDERS_PER_PTB = 10

_POSTED_ORDER = "PostedOrder"
_FILLED_TAKER = "FilledTakerOrder"
_FILLED_MAKER = "FilledMakerOrders"
_FILL_RECEIPT = "OrderbookFillReceipt"
_CANCELED_ORDER = "CanceledOrder"
_REDUCED_ORDER = "ReducedOrder"


def event_type_name(event: Mapping[str, Any]) -> str:
    if not isinstance(event, Mapping):
        return ""
    contents = event.get("contents") if isinstance(event.get("contents"), Mapping) else None
    type_obj = (contents or {}).get("type") if contents else event.get("type")
    if isinstance(type_obj, Mapping):
        text = str(type_obj.get("repr") or type_obj.get("name") or "")
    else:
        text = str(type_obj or event.get("type") or "")
    return text.rsplit("::", 1)[-1]


def event_payload(event: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(event, Mapping):
        return {}
    contents = event.get("contents") if isinstance(event.get("contents"), Mapping) else None
    raw = None
    if contents and isinstance(contents.get("json"), Mapping):
        raw = contents.get("json")
    elif isinstance(event.get("json"), Mapping):
        raw = event.get("json")
    elif isinstance(event.get("parsedJson"), Mapping):
        raw = event.get("parsedJson")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _norm_id(value: Any) -> str:
    text = str(value or "").strip()
    if text.endswith("n") and text[:-1].isdigit():
        text = text[:-1]
    return text


def _intish(value: Any) -> int:
    text = _norm_id(value)
    try:
        return int(Decimal(text))
    except Exception:
        return 0


def map_events_to_children(
    events: Sequence[Mapping[str, Any]],
    expected_children: Sequence[Mapping[str, Any]],
    *,
    account_id: Optional[str] = None,
    market_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Map Aftermath Move events to ladder children.

    Transaction SUCCESS is not enough: each child must match a PostedOrder
    and/or fill event. Unmatched children stay unknown.
    """
    posted_by_client: Dict[str, Dict[str, Any]] = {}
    posted_by_order: Dict[str, Dict[str, Any]] = {}
    fill_size: Dict[str, int] = {}
    remaining_size: Dict[str, int] = {}
    taker_fills: List[Dict[str, Any]] = []
    wanted_account = _norm_id(account_id)
    wanted_market = str(market_id or "").strip().lower()

    for event in events or []:
        kind = event_type_name(event)
        payload = event_payload(event)
        ch = str(payload.get("ch_id") or payload.get("marketId") or payload.get("market_id") or "").strip().lower()
        if wanted_market and ch and ch != wanted_market:
            continue
        acct = _norm_id(payload.get("account_id") or payload.get("accountId") or payload.get("taker_account_id"))
        if kind == _POSTED_ORDER:
            if wanted_account and acct and acct != wanted_account:
                continue
            client = _norm_id(payload.get("client_order_id") or payload.get("clientOrderId"))
            oid = _norm_id(payload.get("order_id") or payload.get("orderId"))
            row = {
                "order_id": oid,
                "client_order_id": client,
                "order_size": _intish(payload.get("order_size") or payload.get("size")),
                "payload": payload,
            }
            if client:
                posted_by_client[client] = row
            if oid:
                posted_by_order[oid] = row
        elif kind == _FILL_RECEIPT:
            oid = _norm_id(payload.get("order_id") or payload.get("orderId"))
            if oid:
                fill_size[oid] = fill_size.get(oid, 0) + _intish(payload.get("size"))
        elif kind == _FILLED_MAKER:
            for item in payload.get("events") or payload.get("fills") or []:
                if not isinstance(item, Mapping):
                    continue
                oid = _norm_id(item.get("order_id") or item.get("orderId"))
                if not oid:
                    continue
                fill_size[oid] = fill_size.get(oid, 0) + _intish(item.get("size"))
                rem = item.get("sizeRemaining") or item.get("size_remaining")
                if rem is not None:
                    remaining_size[oid] = _intish(rem)
        elif kind == _FILLED_TAKER:
            taker_fills.append(payload)

    results: List[Dict[str, Any]] = []
    used_orders: set[str] = set()
    for index, child in enumerate(expected_children):
        client = _norm_id(child.get("clientOrderId") or child.get("client_order_id"))
        posted = posted_by_client.get(client) if client else None
        if posted is None:
            # unique unused posted row matching size if only one left
            posted = None
        oid = str((posted or {}).get("order_id") or "")
        filled = fill_size.get(oid, 0) if oid else 0
        posted_size = int((posted or {}).get("order_size") or 0)
        rem = remaining_size.get(oid)
        if rem is None and posted_size:
            rem = max(0, posted_size - filled)
        state = "unknown"
        if posted and filled <= 0:
            state = "resting"
        elif posted and rem is not None and rem > 0 and filled > 0:
            state = "partial"
        elif posted and filled > 0 and (rem == 0 or rem is None):
            state = "filled"
        elif not posted and taker_fills:
            # Immediate taker fill: consume one unused taker fill.
            state = "filled"
            taker_fills.pop(0)
        if oid:
            used_orders.add(oid)
        results.append({
            "index": int(child.get("index", index)),
            "state": state,
            "order_id": oid or None,
            "client_order_id": client or None,
            "filled_size": filled,
            "remaining_size": rem,
            "source": "effects",
        })
    confirmed = [r for r in results if r["state"] in {"resting", "filled", "partial"}]
    unknown = [r for r in results if r["state"] == "unknown"]
    return {
        "children": results,
        "confirmed": confirmed,
        "unknown": unknown,
        "posted_count": len(posted_by_client) or len(posted_by_order),
        "confirmed_count": len(confirmed),
        "unknown_count": len(unknown),
    }
