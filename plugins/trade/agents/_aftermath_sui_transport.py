"""Product-owned Aftermath transport selection, signed record and recovery policies."""
import os
from pathlib import Path

from tradecore.venues._aftermath_store import SignedTransactions
from tradecore.venues._aftermath_sui_transport import (
    AFTERMATH_SUI_DIRECT_MAX_ORDERS_PER_PTB, _RETRY_AFTER_UNTIL,
    artifact_public_fields, clear_retry_after, decode_transaction_bytes, event_payload,
    event_type_name, filter_new_live_orders, honor_retry_after, map_events_to_children,
    note_retry_after, order_ids_from_live, parse_retry_after_seconds, signing_digest_b58,
    sui_intent_signing_digest, sui_transaction_digest_b58, sui_transaction_digest_bytes, time,
)

WRITE_LOG_PATH = Path(os.environ.get("AFTERMATH_WRITE_LOG_PATH") or "/root/.hermes/cache/aftermath/aftermath-write-diagnostics.jsonl")


def signed_tx_dir() -> Path:
    override = os.environ.get("AFTERMATH_SIGNED_TX_DIR")
    if override:
        path = Path(override)
    else:
        home = os.environ.get("HERMES_HOME") or "/root/.hermes"
        path = Path(home) / "cache" / "aftermath" / "signed-tx"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def submission_transport() -> str:
    raw = str(os.environ.get("AFTERMATH_SUBMISSION_TRANSPORT") or "").strip().lower()
    if raw in {"sui_direct", "aftermath_api"}:
        return raw
    if raw:
        raise ValueError("Unsupported Aftermath submission transport")
    return "aftermath_api"


_store = SignedTransactions(signed_tx_dir)
persist_signed_transaction = _store.persist
load_signed_transaction = _store.load
reserve_submission = _store.reserve
assert_available = _store.assert_available
