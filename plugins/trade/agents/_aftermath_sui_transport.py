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
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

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

    Rust ``TransactionData::digest`` uses ``default_hash(self)``: Blake2b-256 of
    the BCS-encoded TransactionData. TypeScript ``getDigestFromBytes`` hashes
    those same BCS bytes (no intent prefix, no ``TransactionData::`` type tag)
    then Base58-encodes. Distinct from the intent signing digest.
    """
    return hashlib.blake2b(transaction_data, digest_size=32).digest()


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
