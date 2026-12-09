"""Bulk Trade exchange agent for the /trade stack.

Credentials (``.env`` / environment):
  ``BULK_<ALIAS>_ACCOUNT``             account public key (base58)
  ``BULK_<ALIAS>_AGENT_PRIVATE_KEY``   agent signer key (required for discovery
                                        and signed writes)
  Optional: ``BULK_<ALIAS>_BASE_URL``  default https://mainnet-api1.bulk.trade/api/v1

Reads use unsigned POST /account {type: fullAccount, user}.
Writes use signed POST /order (new_order, ladder, cancel_order_group, close_position,
set_tp, set_sl).

Wizard Positions Management lists via operation ``positions_management``,
which is an alias of the same fullAccount snapshot as ``positions_orders``.
Bulk-native ``close_position``, ``set_tp`` and ``set_sl`` are supported.

Signing
-------
Transactions are signed with the Bulk "wincode" canonical binary format, the
same layout the official ``bulk-keychain`` SDK produces. The 4 October 2026
upgrade moved the wire to transaction ``version 12``: the signed message is
prefixed with ``0c 00 00 00`` (u32 LE version 12) and the JSON envelope
declares ``"version": 12``. Version 11 (and an omitted version) uses the
versionless framing ``[u64 count][actions][u64 nonce][32 account][1 domain]``.

The two framings are mutually exclusive: the node selects its parser from the
envelope's ``version`` field, so v12 bytes sent without ``"version": 12`` are
parsed as v11 and rejected. Conditional actions (``st``/``tp``) additionally
carry trailing ``commission``/``slippage`` Option tags that the pre-upgrade
layout lacked, so a pre-upgrade conditional encoder is rejected under both
framings.
"""

from __future__ import annotations

import json
import logging
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ..canonical import (
    CanonicalBalance,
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
    sanitize_error_message,
)

logger = logging.getLogger(__name__)

name = "bulk"
DEFAULT_API_BASE = "https://mainnet-api1.bulk.trade/api/v1"
API_TIMEOUT_SECONDS = 20
DEFAULT_UNIT = "USDC"
# Ladder children are submitted as multiple signed POST /order transactions.
# Each transaction carries up to LADDER_BATCH_SIZE limit actions.
# Example: 70 orders -> batches of 50 + 20; 110 -> 50 + 50 + 10; 200 -> 50×4.
LADDER_BATCH_SIZE = 50
LADDER_BATCH_PAUSE_SECONDS = 5.0
# On HTTP 429, retry the *same* batch with exponential backoff before giving up.
# Bounded retries only — do not probe the live rate limit by inventing extra traffic.
LADDER_BATCH_MAX_RETRIES = 3
LADDER_BATCH_RETRY_BASE_SECONDS = 5.0
# Cancel group uses the same chunk size: side-filtered `cx` actions, not symbol-wide
# `cxa` (cxa would also cancel the opposite side on that symbol).
CANCEL_BATCH_SIZE = 50
CANCEL_BATCH_PAUSE_SECONDS = 5.0
CANCEL_BATCH_MAX_RETRIES = 3
CANCEL_BATCH_RETRY_BASE_SECONDS = 5.0

# Bulk transaction wire/signing schema version.
#
# Bulk's own signed-message formula (docs.bulk.trade/api-reference/signing.md)
# has NO version prefix:
#
#     binary_message = wincode_serialize(actions)
#                   || nonce_le_u64 || account_pubkey_32_bytes || domain_u8
#
# and the published request envelope has no "version" field. The 4 October
# 2026 upgrade note only requires the CONDITIONAL-action schema to change
# (trailing commission/slippage Option tags); it does not document a version
# prefix on the signed bytes.
#
# The two framings are:
#   * "versionless" (version 11): no u32 prefix, no "version" envelope field.
#   * "version 12":  u32 LE prefix 0c 00 00 00 + "version": 12 in the envelope
#                   (the field MUST be first in the JSON object - Bulk
#                   deserializes the envelope as a struct and rejects
#                   "version must precede actions").
#
# The two networks verify DIFFERENT framings. Both facts were established
# live, with real orders:
#   * TESTNET  (exchange-api.bulk.trade) accepts the version-12-prefixed
#               bytes and REJECTS the versionless bytes with
#               {"error":{"message":"bad signature"}}.
#   * MAINNET  (mainnet-api1.bulk.trade) verifies the VERSIONLESS bytes
#               (commit f288175 confirmed this with a live order) and rejects
#               the version-12-prefixed bytes with "bad signature".
#
# This split is what made the 2026-11-27 18:39 production take-profit fail:
# the revision that deployed version 12 to mainnet produced a signature the
# mainnet node refused, so the transaction never reached order admission and
# no order row was ever created.
#
# A signature failure happens BEFORE order admission and therefore creates
# NO order history row, so re-signing the same actions with the other framing
# can never duplicate an order.
#
# ---------------------------------------------------------------------------
# SIGNING LAYOUTS (the real axis)
# ---------------------------------------------------------------------------
# Bulk does not have independent "framing" and "payload" knobs. It has a set
# of SIGNING LAYOUTS, and each layout determines BOTH the batch prefix AND
# the per-action field arities. The layouts are exactly those of the official
# bulk-keychain SDK (v0.1.31 `SigningLayout`, v0.1.32 "always v12"):
#
#   layout   batch prefix                      market limit cond
#   ------   --------------------------------   ----- ----- ----
#   legacy   (none)                                5     7     6
#   v2       ff*8 "bulk-actions" 02                7     8     7
#   v3       ff*8 "bulk-actions" 03                7     8     7
#   v4       ff*8 "bulk-actions" 04                7     8     8
#   v6       ff*8 "bulk-actions" 06                7     8     8
#   v12      0c 00 00 00                           7     8     8
#
# SDK v0.1.31 NEGOTIATES the layout for the whole batch, in this exact
# precedence:
#
#   1. any action is a transfer            -> V6
#   2. any action is a leaf conditional    -> V4   (stop / takeProfit /
#                                                  range / trailing stop)
#   3. any action carries a builder code   -> V3
#   4. any action carries explicit slippage-> V2
#   5. otherwise                           -> Legacy
#
# SDK v0.1.32 removed the negotiation and always emits v12.
#
# WHICH SDK GENERATION AN ENDPOINT USES:
#   mainnet -> v0.1.31-style (negotiated layouts, NO "version" envelope field)
#   testnet -> v0.1.32-style (always v12, "version": 12 in the envelope)
#
# The endpoint therefore only selects the SDK GENERATION; the LAYOUT is then
# derived PER TRANSACTION from the actions in that transaction. One layout is
# chosen for the whole batch and the prefix, the action arities and the JSON
# envelope are all coupled to it - incompatible layouts are never mixed.
#
# The v0.1.31 Legacy market/limit serialization is the historically proven
# mainnet encoder (commit f288175): market 30 B, limit 42 B, NO trailing
# Option bytes. Its 2026-11-27 16:33 limit orders FILLED on mainnet.

_SIGNING_LAYOUT_LEGACY = "legacy"
_SIGNING_LAYOUT_V2 = "v2"
_SIGNING_LAYOUT_V3 = "v3"
_SIGNING_LAYOUT_V4 = "v4"
_SIGNING_LAYOUT_V6 = "v6"
_SIGNING_LAYOUT_V12 = "v12"

_SIGNING_LAYOUT_PREFIX: Mapping[str, bytes] = {
    _SIGNING_LAYOUT_LEGACY: b"",
    _SIGNING_LAYOUT_V2: b"\xff" * 8 + b"bulk-actions\x02",
    _SIGNING_LAYOUT_V3: b"\xff" * 8 + b"bulk-actions\x03",
    _SIGNING_LAYOUT_V4: b"\xff" * 8 + b"bulk-actions\x04",
    _SIGNING_LAYOUT_V6: b"\xff" * 8 + b"bulk-actions\x06",
    _SIGNING_LAYOUT_V12: struct.pack("<I", 12),
}

# Per-layout action arities: market tuple arity, limit struct field count,
# conditional tuple arity. These are the official SDK's own numbers.
_SIGNING_LAYOUT_ARITY: Mapping[str, Mapping[str, int]] = {
    _SIGNING_LAYOUT_LEGACY: {"market": 5, "limit": 7, "conditional": 6, "range": 8},
    _SIGNING_LAYOUT_V2: {"market": 7, "limit": 8, "conditional": 7, "range": 9},
    _SIGNING_LAYOUT_V3: {"market": 7, "limit": 8, "conditional": 7, "range": 9},
    _SIGNING_LAYOUT_V4: {"market": 7, "limit": 8, "conditional": 8, "range": 11},
    _SIGNING_LAYOUT_V6: {"market": 7, "limit": 8, "conditional": 8, "range": 11},
    _SIGNING_LAYOUT_V12: {"market": 7, "limit": 8, "conditional": 8, "range": 11},
}

# The JSON envelope's "version" field per layout. Only the v12 layout carries
# one; the V2/V3/V4/V6 prefixes are byte-level only and are NOT signalled by
# any envelope field (exactly like SDK v0.1.31, which emits no "version").
_SIGNING_LAYOUT_ENVELOPE_VERSION: Mapping[str, Optional[int]] = {
    _SIGNING_LAYOUT_LEGACY: None,
    _SIGNING_LAYOUT_V2: None,
    _SIGNING_LAYOUT_V3: None,
    _SIGNING_LAYOUT_V4: None,
    _SIGNING_LAYOUT_V6: None,
    _SIGNING_LAYOUT_V12: 12,
}

# The SDK generation an endpoint runs. "v0.1.31" negotiates a layout per
# transaction; "v0.1.32" always signs v12.
_SIGNING_GENERATION_MAINNET = "v0.1.31"
_SIGNING_GENERATION_TESTNET = "v0.1.32"

# Legacy framing constants kept for the per-account override
# (BULK_<ALIAS>_TRANSACTION_VERSION): 11/none/versionless -> the Legacy
# layout; 12 -> the v12 layout.
_TRANSACTION_VERSION_MAINNET = None   # legacy layout on mainnet
_TRANSACTION_VERSION_TESTNET = 12     # v12 layout on testnet

# Transaction-level error messages that mean "the node refused the signed
# bytes" rather than "the order was rejected by a business rule". These are
# returned as HTTP 200 with status "error" and create NO order history row.
_SIGNATURE_ERROR_MESSAGES = ("bad signature", "unauthorized signer")

# A per-account override lets an operator pin the framing for a specific
# account without a code change: BULK_<ALIAS>_TRANSACTION_VERSION=11 or 12.
_TRANSACTION_VERSION_SUFFIXES = ("TRANSACTION_VERSION", "TX_VERSION", "WIRE_VERSION")

# Sentinel so ``version=None`` can mean "versionless framing" while the
# default ("use the account/module default") stays distinguishable.
_VERSION_UNSET = object()

_ALIAS_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")
_BASE58_PATTERN = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,64}$")
_ACCOUNT_SUFFIXES = ("ACCOUNT", "PUBLIC_KEY", "PUBKEY", "USER")
_PRIVATE_KEY_SUFFIXES = ("AGENT_PRIVATE_KEY", "AGENT_PRIVATEKEY", "PRIVATE_KEY", "PRIVATEKEY", "SECRET")
_BASE_URL_SUFFIXES = ("BASE_URL", "API_BASE", "URL")
_AGENT_PUBLIC_KEY_SUFFIXES = ("AGENT_PUBLIC_KEY", "AGENT_PUBKEY", "SIGNER", "SIGNER_PUBLIC_KEY")
_SIGNATURE_DOMAIN_SUFFIXES = ("SIGNATURE_DOMAIN", "DOMAIN", "NETWORK")

# ── universal progress capability (Phase C) ──
AGENT_LADDER_PROGRESS_MODE = "batch"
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
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _combined_bulk_env() -> Dict[str, Tuple[str, str, str]]:
    """Return BULK_* env values, preferring process env over ~/.hermes/.env."""
    out: Dict[str, Tuple[str, str, str]] = {}
    for key, value in os.environ.items():
        if key.upper().startswith("BULK_"):
            out.setdefault(key.upper(), (key, str(value), "env"))
    for key, value in _load_dotenv_values(_hermes_home() / ".env").items():
        if key.upper().startswith("BULK_"):
            out.setdefault(key.upper(), (key, str(value), "dotenv"))
    return out


def _parse_alias_and_suffix(upper_key: str) -> Optional[Tuple[str, str]]:
    if not upper_key.startswith("BULK_"):
        return None
    rest = upper_key[len("BULK_") :]
    suffixes = sorted(
        set(
            _ACCOUNT_SUFFIXES + _PRIVATE_KEY_SUFFIXES + _BASE_URL_SUFFIXES
            + _AGENT_PUBLIC_KEY_SUFFIXES + _SIGNATURE_DOMAIN_SUFFIXES
            + _TRANSACTION_VERSION_SUFFIXES
        ),
        key=len,
        reverse=True,
    )
    for suffix in suffixes:
        token = "_" + suffix
        if rest.endswith(token):
            alias = rest[: -len(token)]
            if alias and _ALIAS_PATTERN.match(alias):
                return alias, suffix
    alias, _, suffix = rest.rpartition("_")
    if alias and suffix and _ALIAS_PATTERN.match(alias):
        return alias, suffix
    return None


def _discover_credential_map() -> Dict[str, Dict[str, str]]:
    buckets: Dict[str, Dict[str, str]] = {}
    for upper_key, (_actual, value, _source) in _combined_bulk_env().items():
        parsed = _parse_alias_and_suffix(upper_key)
        if parsed is None:
            continue
        alias_upper, suffix = parsed
        alias = alias_upper.lower()
        slot = buckets.setdefault(alias, {})
        val = str(value or "").strip()
        if suffix in _ACCOUNT_SUFFIXES:
            slot.setdefault("account_pubkey", val)
        elif suffix in _PRIVATE_KEY_SUFFIXES:
            slot.setdefault("agent_private_key", val)
        elif suffix in _BASE_URL_SUFFIXES:
            slot.setdefault("base_url", val.rstrip("/"))
        elif suffix in _AGENT_PUBLIC_KEY_SUFFIXES:
            slot.setdefault("agent_public_key", val)
        elif suffix in _SIGNATURE_DOMAIN_SUFFIXES:
            slot.setdefault("signature_domain", val.lower())
        elif suffix in _TRANSACTION_VERSION_SUFFIXES:
            slot.setdefault("transaction_version", val.strip())

    complete: Dict[str, Dict[str, str]] = {}
    for alias, fields in buckets.items():
        account_pubkey = str(fields.get("account_pubkey") or "").strip()
        agent_private_key = str(fields.get("agent_private_key") or "").strip()
        if account_pubkey and agent_private_key:
            complete[alias] = fields
    return complete


def list_accounts() -> list[str]:
    return sorted(_discover_credential_map().keys())


def capabilities() -> list[str]:
    # positions_management is the wizard list op (alias of positions_orders).
    # set_tp / set_sl use Bulk's native conditional orders (tp/st) on the
    # exchange trigger book; close_position submits a reduce-only market order.
    return [
        "balance",
        "positions_orders",
        "positions_management",
        "new_order",
        "ladder",
        "cancel_order_group",
        "resolve_instrument",
        "list_instruments",
        "market_price",
        "set_tp",
        "set_sl",
        "close_position",
    ]


def _is_testnet_endpoint(base_url: Any) -> bool:
    """True when the base URL points at Bulk's testnet."""
    return "exchange-api.bulk.trade" in str(base_url or "").lower()


def _default_transaction_version(credentials: Mapping[str, str]) -> Optional[int]:
    """The framing this endpoint is expected to verify.

    Mainnet verifies the versionless bytes, testnet verifies the version-12
    bytes. Both were established live with real orders.
    """
    base = str((credentials or {}).get("base_url") or DEFAULT_API_BASE)
    if _is_testnet_endpoint(base):
        return _TRANSACTION_VERSION_TESTNET
    return _TRANSACTION_VERSION_MAINNET


def _transaction_version_for(credentials: Mapping[str, str]) -> Optional[int]:
    """Resolve the transaction framing version for one account.

    An explicit per-account override (``BULK_<ALIAS>_TRANSACTION_VERSION``)
    wins; otherwise the endpoint's default framing is used. ``11``,
    ``versionless`` and ``none`` select the legacy versionless framing.
    """
    raw = str((credentials or {}).get("transaction_version") or "").strip().lower()
    if raw:
        if raw in {"none", "versionless", "legacy", "v11", "11"}:
            return None
        try:
            return int(raw)
        except ValueError:
            pass
    return _default_transaction_version(credentials)


# ---------------------------------------------------------------------------
# Layout selection
# ---------------------------------------------------------------------------

# The action keys that Bulk's SDK treats as a "leaf conditional" - a stop, a
# take-profit, a range/OCO or a trailing stop. A transaction containing any of
# them is signed with the V4 layout.
_LEAF_CONDITIONAL_KEYS = ("st", "tp", "rng", "trl")

# The action key that Bulk's SDK treats as a transfer (V6 layout).
_TRANSFER_KEYS = ("tra", "sfa")


def _signing_generation_for(credentials: Mapping[str, str]) -> str:
    """Which SDK generation this endpoint runs.

    mainnet runs the v0.1.31-style negotiated layouts; testnet runs the
    v0.1.32-style always-v12 signing.
    """
    base = str((credentials or {}).get("base_url") or DEFAULT_API_BASE)
    if _is_testnet_endpoint(base):
        return _SIGNING_GENERATION_TESTNET
    return _SIGNING_GENERATION_MAINNET


def _action_contains_transfer(action: Mapping[str, Any]) -> bool:
    """True when the action is a transfer (SDK: ``Action::Transfer``)."""
    return any(key in action for key in _TRANSFER_KEYS)


def _action_contains_leaf_conditional(action: Mapping[str, Any]) -> bool:
    """True for a stop / take-profit / range / trailing-stop action."""
    return any(key in action for key in _LEAF_CONDITIONAL_KEYS)


def _action_has_builder_code(action: Mapping[str, Any]) -> bool:
    """True when the action carries a builder code (a.k.a. commission)."""
    for key in ("m", "l", "st", "tp", "rng", "trl"):
        row = action.get(key)
        if isinstance(row, Mapping) and isinstance(row.get("builderCode"), Mapping):
            return True
    return False


def _action_has_explicit_slippage(action: Mapping[str, Any]) -> bool:
    """True when the action carries an explicit slippage value.

    Bulk only accepts slippage on market orders, so this is a market-order
    property - matching the SDK, where the slippage field lives on the order
    itself and not on the conditional orders.
    """
    row = action.get("m")
    if isinstance(row, Mapping) and row.get("slippage") is not None:
        return True
    return False


def _select_signing_layout(
    actions: list[Mapping[str, Any]],
    generation: str = _SIGNING_GENERATION_MAINNET,
) -> str:
    """Choose the signing layout for ONE whole transaction batch.

    This mirrors the official SDK v0.1.31 ``serialize_actions_for_sdk_signing``
    precedence exactly:

        transfer            -> V6
        leaf conditional    -> V4
        builder code        -> V3
        explicit slippage   -> V2
        otherwise           -> Legacy

    The v0.1.32 generation dropped the negotiation and always signs v12.

    The layout is chosen ONCE for the entire batch, and the caller couples the
    batch prefix, the action arities and the JSON envelope to that single
    layout - incompatible layouts are never mixed within a transaction.
    """
    if generation == _SIGNING_GENERATION_TESTNET:
        return _SIGNING_LAYOUT_V12
    if any(_action_contains_transfer(a) for a in actions):
        return _SIGNING_LAYOUT_V6
    if any(_action_contains_leaf_conditional(a) for a in actions):
        return _SIGNING_LAYOUT_V4
    if any(_action_has_builder_code(a) for a in actions):
        return _SIGNING_LAYOUT_V3
    if any(_action_has_explicit_slippage(a) for a in actions):
        return _SIGNING_LAYOUT_V2
    return _SIGNING_LAYOUT_LEGACY


def _signing_layout_arity(layout: str) -> Mapping[str, int]:
    try:
        return _SIGNING_LAYOUT_ARITY[layout]
    except KeyError:
        raise ValueError(f"Unsupported Bulk signing layout: {layout!r}")


def _signing_layout_prefix(layout: str) -> bytes:
    try:
        return _SIGNING_LAYOUT_PREFIX[layout]
    except KeyError:
        raise ValueError(f"Unsupported Bulk signing layout: {layout!r}")


def _signing_layout_envelope_version(layout: str) -> Optional[int]:
    try:
        return _SIGNING_LAYOUT_ENVELOPE_VERSION[layout]
    except KeyError:
        raise ValueError(f"Unsupported Bulk signing layout: {layout!r}")


def _lookup_credentials(account: str) -> Optional[Dict[str, str]]:
    alias = str(account or "").strip().lower()
    if not alias:
        return None
    fields = _discover_credential_map().get(alias)
    if not fields:
        return None
    account_pubkey = str(fields.get("account_pubkey") or "").strip()
    agent_private_key = str(fields.get("agent_private_key") or "").strip()
    if not _BASE58_PATTERN.match(account_pubkey):
        return None
    return {
        "account": alias,
        "account_pubkey": account_pubkey,
        "agent_private_key": agent_private_key,
        "agent_public_key": str(fields.get("agent_public_key") or "").strip(),
        "signature_domain": str(fields.get("signature_domain") or "").strip().lower(),
        "base_url": fields.get("base_url") or DEFAULT_API_BASE,
        "transaction_version": str(fields.get("transaction_version") or "").strip(),
    }


def _redact(text: Any, credentials: Optional[Mapping[str, str]] = None) -> str:
    rendered = str(text or "")
    if credentials:
        for key in ("agent_private_key",):
            value = str(credentials.get(key) or "").strip()
            if len(value) >= 4:
                rendered = rendered.replace(value, "***")
    rendered = re.sub(r"(?i)(BULK_[A-Z0-9_]+_(?:AGENT_)?PRIVATE_?KEY\s*=\s*)([^\s,;}\"']+)", r"\1***", rendered)
    return sanitize_error_message(rendered)


def _raise_http_error(exc: urllib.error.HTTPError) -> None:
    raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
    message = raw or str(exc)
    retry_after_raw = None
    try:
        retry_after_raw = exc.headers.get("Retry-After") if exc.headers else None
    except Exception:  # noqa: BLE001
        retry_after_raw = None
    text = f"HTTP {exc.code}: {message}"
    if retry_after_raw:
        text = f"{text} (Retry-After: {retry_after_raw})"
    err = RuntimeError(text)
    setattr(err, "http_status", int(exc.code))
    if retry_after_raw is not None:
        setattr(err, "retry_after", retry_after_raw)
    raise err from exc


def _post_json(base_url: str, path: str, payload: Mapping[str, Any], headers: Optional[Mapping[str, str]] = None) -> Any:
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    body = json.dumps(dict(payload), separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "Hermes-KAM-BulkAgent/1.0",
            **dict(headers or {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT_SECONDS) as resp:  # noqa: S310 HTTPS API
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        _raise_http_error(exc)
    except urllib.error.URLError as exc:
        raise RuntimeError(str(exc.reason or exc)) from exc
    raise RuntimeError("Bulk HTTP POST failed without a response")


def _get_json(base_url: str, path: str, query: Optional[Mapping[str, Any]] = None) -> Any:
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    if query:
        url = f"{url}?{urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": "Hermes-KAM-BulkAgent/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT_SECONDS) as resp:  # noqa: S310 HTTPS API
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        _raise_http_error(exc)
    except urllib.error.URLError as exc:
        raise RuntimeError(str(exc.reason or exc)) from exc
    raise RuntimeError("Bulk HTTP GET failed without a response")


def _account_query(credentials: Mapping[str, str], query_type: str = "fullAccount") -> Any:
    return _post_json(
        str(credentials.get("base_url") or DEFAULT_API_BASE),
        "/account",
        {"type": query_type, "user": str(credentials.get("account_pubkey") or "")},
    )


def _conditional_orders(credentials: Mapping[str, str]) -> list[Dict[str, Any]]:
    """Return every live conditional (trigger-book) order for the account.

    Bulk keeps conditional orders on a separate trigger book. The dedicated
    ``openOrders`` query is documented to include "conditional orders parked
    in conditional books", so it is the authoritative source for TP/SL state;
    the ``fullAccount`` snapshot may not carry them.
    """
    payload = _account_query(credentials, "openOrders")
    rows: list[Dict[str, Any]] = []
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            row = item.get("openOrder")
            rows.append(dict(row) if isinstance(row, dict) else dict(item))
    elif isinstance(payload, dict):
        raw = payload.get("openOrders")
        if isinstance(raw, list):
            rows.extend(dict(r) for r in raw if isinstance(r, dict))
        else:
            for item in payload.get("data") or []:
                if isinstance(item, dict):
                    row = item.get("openOrder")
                    rows.append(dict(row) if isinstance(row, dict) else dict(item))
    return rows


def _decimal(value: Any, default: str = "0") -> Decimal:
    try:
        if value is None or value == "":
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def _money(value: Any) -> str:
    return str(_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _plain_decimal(value: Any) -> str:
    dec = _decimal(value)
    if dec == dec.to_integral_value():
        return str(dec.quantize(Decimal("1")))
    return format(dec.normalize(), "f")


def _is_rate_limit_error(exc: BaseException) -> bool:
    status = getattr(exc, "http_status", None)
    if status == 429:
        return True
    text = str(exc).lower()
    return "http 429" in text or "too many requests" in text or "rate limit" in text or "rate_limited" in text


POST_WRITE_STATUS_UNKNOWN_MESSAGE = (
    "One or more orders may already have been submitted. "
    "Do not retry this ladder until open orders are reconciled."
)


def _retry_after_seconds(exc: BaseException) -> Optional[float]:
    """Parse Retry-After from a Bulk HTTP error when the exchange provides one."""
    raw = getattr(exc, "retry_after", None)
    if raw is None:
        match = re.search(r"retry-after\s*[:=]?\s*(\d+(?:\.\d+)?)", str(exc), flags=re.IGNORECASE)
        raw = match.group(1) if match else None
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    # Cap a single wait so a bad header cannot stall the wizard for minutes.
    return min(value, 60.0)


def _submit_order_with_retries(
    credentials: Mapping[str, str],
    actions: list[Mapping[str, Any]],
    *,
    max_retries: int,
    base_sleep: float,
    label: str,
    batch_index: int,
) -> Dict[str, Any]:
    """Submit one multi-action POST /order, retrying only on HTTP 429.

    Retries are bounded and only re-send the same batch payload after a pause.
    This is recovery, not rate-limit probing.
    """
    attempts = max(0, int(max_retries)) + 1
    last_exc: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            return _submit_order(credentials, actions)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if not _is_rate_limit_error(exc) or attempt + 1 >= attempts:
                raise
            delay = _retry_after_seconds(exc)
            if delay is None:
                delay = float(base_sleep) * (2 ** attempt)
            delay = max(0.5, min(float(delay), 60.0))
            logger.warning(
                "Bulk %s batch %s rate-limited (attempt %s/%s); sleeping %.1fs then retrying same batch",
                label,
                batch_index,
                attempt + 1,
                attempts,
                delay,
            )
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def _is_ambiguous_submission_error(exc: BaseException) -> bool:
    """Return True when a POST /order attempt may have reached Bulk."""
    if isinstance(exc, TimeoutError):
        return True
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "timed out",
            "timeout",
            "temporarily unavailable",
            "connection reset",
            "connection aborted",
            "remote end closed",
            "http post failed without a response",
        )
    )


# ---------------------------------------------------------------------------
# Execution evidence
# ---------------------------------------------------------------------------
#
# Bulk reports the outcome of a submitted order as TAGGED status objects:
#
#   {"filled":          {"oid": "...", "totalSz": -0.1, "avgPx": 100025.5}}
#   {"working":         {"oid": "...", "filledSz": -0.05, "remainingSz": -0.05}}
#   {"partiallyFilled": {"oid": "...", "totalSz": -0.1, "avgPx": 100025.5}}
#   {"cancelledIoc":    {"oid": "...", "filledSz": -0.05}}
#
# Size fields are SIGNED: negative means the sell side. A single transaction
# can carry SEVERAL tags for the same order - a filled market IOC is reported
# as BOTH "working" and "filled" - so the tags must be read as a SET and
# ranked, never as a single exclusive value.
#
# The size fields are the EXECUTION EVIDENCE: they say how much actually
# traded, which is what distinguishes "filled and then cancelled" from
# "cancelled without ever filling".

# How terminal each tag is. Higher wins. A tag that is not listed ranks 0.
_STATUS_RANK: Mapping[str, int] = {
    # rejected / error - the order never traded
    "error": 100,
    "rejectedInvalid": 100,
    "rejectedRiskLimit": 100,
    "rejectedCrossing": 100,
    "rejectedDuplicate": 100,
    "cancelOneRejected": 100,
    "cancelAllRejected": 100,
    # terminal without any execution
    "cancelledReduceOnly": 90,
    "cancelledSelfCrossing": 90,
    "cancelledRiskLimit": 90,
    "triggerFailed": 90,
    # execution happened
    "filled": 80,
    "partiallyFilled": 70,
    # the order was cancelled - possibly AFTER a partial fill
    "cancelledIoc": 60,
    "cancelled": 55,
    "siblingCancelled": 55,
    # non terminal
    "working": 40,
    "resting": 30,
    "triggered": 30,
}

# The tags that mean "this order traded something".
_FILL_TAGS = ("filled", "partiallyFilled")
# The tags that mean "this order was cancelled" (possibly after a fill).
_CANCEL_TAGS = ("cancelledIoc", "cancelled", "cancelledRiskLimit",
                "cancelledSelfCrossing", "cancelledReduceOnly",
                "siblingCancelled", "triggerFailed")
# The tags that mean "this order was refused and never traded".
_REJECT_TAGS = ("rejectedInvalid", "rejectedRiskLimit", "rejectedCrossing",
                "rejectedDuplicate", "error", "cancelOneRejected",
                "cancelAllRejected")


def _execution_evidence(payload: Any) -> Dict[str, Any]:
    """Extract the execution evidence from a Bulk order response.

    Returns a dict with:

    ``statuses``       the distinct status tags, in the order they appeared
    ``filled_sz``      the absolute quantity that actually traded (0.0 when
                       nothing traded)
    ``signed_filled``  the signed quantity as Bulk reported it
    ``total_sz``       the signed total order size, when reported
    ``remaining_sz``   the signed quantity still open, when reported
    ``order_ids``      the order ids seen in the response
    ``avg_px``         the average fill price, when reported
    """
    tags: list[str] = []
    sizes: dict[str, Decimal] = {}
    totals: dict[str, Decimal] = {}
    remainings: dict[str, Decimal] = {}
    filled_from_total: dict[str, Decimal] = {}
    fill_from_sz: dict[str, Decimal] = {}
    ids: list[str] = []
    avg_px: Optional[Decimal] = None

    def _num(value: Any) -> Optional[Decimal]:
        if value is None:
            return None
        try:
            parsed = Decimal(str(value))
        except Exception:  # noqa: BLE001 - a non-numeric field is ignored
            return None
        return parsed if parsed.is_finite() else None

    def visit(value: Any, tag: Optional[str] = None) -> None:
        """Walk the response.

        ``tag`` is the STATUS TAG whose body is being read. That matters
        because the size fields mean different things under different tags:
        under ``filled`` the ``totalSz`` IS the filled quantity, while under
        ``working`` it is the order size and the fill is ``filledSz``.
        """
        nonlocal avg_px
        if isinstance(value, Mapping):
            for key, inner in value.items():
                this_tag = key if key in _STATUS_RANK else tag
                if key in _STATUS_RANK and key not in tags:
                    tags.append(key)
                if key in ("oid", "orderId", "order_id") and isinstance(inner, str) and inner:
                    if inner not in ids:
                        ids.append(inner)
                if key in ("filledSz", "fillSz", "filledSize") and isinstance(inner, (int, float, str)):
                    parsed = _num(inner)
                    if parsed is not None:
                        sizes[key] = parsed
                        # An explicit filledSz is always the filled
                        # quantity, even when it is zero: "working" with
                        # filledSz 0 means nothing has traded yet.
                        fill_from_sz[key] = parsed
                if key in ("totalSz", "origSz", "sz", "originalSize") and isinstance(inner, (int, float, str)):
                    parsed = _num(inner)
                    if parsed is not None:
                        totals[key] = parsed
                        # Under a FILL tag the total size IS the filled
                        # quantity (the order was filled in full); the
                        # sibling "working" tag may still report filledSz 0.
                        if key == "totalSz" and this_tag in _FILL_TAGS:
                            filled_from_total[key] = parsed
                if key in ("remainingSz",) and isinstance(inner, (int, float, str)):
                    parsed = _num(inner)
                    if parsed is not None:
                        remainings[key] = parsed
                if key in ("avgPx", "vwap", "price") and isinstance(inner, (int, float, str)):
                    parsed = _num(inner)
                    if parsed is not None:
                        # The fill tag's average price wins; a "working" tag
                        # may carry a vwap of 0 before anything traded.
                        if this_tag in _FILL_TAGS:
                            avg_px = parsed
                        elif avg_px is None or avg_px == 0:
                            avg_px = parsed
                if isinstance(inner, (Mapping, list)):
                    visit(inner, this_tag)
        elif isinstance(value, list):
            for child in value:
                visit(child, tag)

    visit(payload)

    filled_sz = Decimal("0")
    if fill_from_sz:
        # An explicit filledSz is authoritative when it is non-zero.
        best_sz = max(fill_from_sz.values(), key=abs)
        if best_sz != 0:
            filled_sz = best_sz
    if filled_sz == 0 and filled_from_total:
        # A "filled" tag with no non-zero filledSz: totalSz IS the filled
        # quantity (the order was filled in full). The "working" sibling tag
        # may still report filledSz 0.
        filled_sz = max(filled_from_total.values(), key=abs)
    total_sz = None
    if totals:
        total_sz = next(iter(totals.values()))
    remaining_sz = None
    if remainings:
        remaining_sz = next(iter(remainings.values()))

    return {
        "statuses": tags,
        "filled_sz": abs(filled_sz),
        "signed_filled": filled_sz,
        "total_sz": abs(total_sz) if total_sz is not None else None,
        "signed_total": total_sz,
        "remaining_sz": abs(remaining_sz) if remaining_sz is not None else None,
        "signed_remaining": remaining_sz,
        "order_ids": ids,
        "avg_px": avg_px,
    }


def _classify_execution(payload: Any) -> Dict[str, Any]:
    """Classify a Bulk order response using EXECUTION EVIDENCE.

    The previous rule was "exactly one status tag, otherwise unknown", which
    turned a FILLED market IOC - reported as BOTH "working" and "filled" -
    into "unknown" and made the agent report a successful close as
    CLOSE_OUTCOME_UNKNOWN (production, 2026-11-29).

    The rules now:

    * a rejection wins over everything: the order never traded;
    * a FILL tag wins over a cancellation: a partially filled IOC that was
      then cancelled has still CONFIRMED EXECUTION, and the cancellation of
      the remainder must not erase it;
    * a cancellation with no fill means "cancelled without fill";
    * a fill with the full size means "filled", with less means "partial";
    * a non-terminal tag means "pending";
    * anything else is genuinely unknown.

    ``execution`` carries the extracted evidence so the caller can compare it
    with the live position state.
    """
    evidence = _execution_evidence(payload)
    tags = list(evidence["statuses"])
    filled_sz = evidence["filled_sz"]
    total_sz = evidence["total_sz"]

    rejected = [t for t in tags if t in _REJECT_TAGS]
    cancelled = [t for t in tags if t in _CANCEL_TAGS]
    filled = [t for t in tags if t in _FILL_TAGS]
    pending = [t for t in tags if t in ("working", "resting", "triggered")]

    # CONFIRMED EXECUTION is the pivot.
    #
    # A fill tag with a non-zero quantity is proof that something traded.
    # Once that is established, a cancellation or a rejection of the
    # REMAINDER must NOT erase it - that is the partially filled IOC that
    # was then cancelled. This is exactly the case the old all-or-nothing
    # rule destroyed: it turned "working" + "filled" into "unknown" and
    # made the agent report a successful close as CLOSE_OUTCOME_UNKNOWN
    # (production, 2026-11-29).
    #
    # A fill tag with NO quantity is weaker: the fill is asserted but not
    # measured. If a rejection tag is present as well, the two may belong
    # to DIFFERENT orders in one batch, and nothing in the response says
    # which - so the outcome is genuinely unknown.
    confirmed_execution = filled_sz > 0
    asserted_fill = bool(filled)

    if confirmed_execution:
        if "partiallyFilled" in filled:
            # The exchange says PARTIALLY filled; that is the answer,
            # whatever the measured quantity happens to be.
            outcome = "partially_filled"
        elif "filled" in filled:
            outcome = "filled" if (total_sz is None or
                                   filled_sz + Decimal("1e-12") >= total_sz) else "partially_filled"
        else:
            outcome = "partially_filled"
        if cancelled:
            # The remainder was cancelled - the execution stands.
            outcome = "filled_cancelled" if outcome == "filled" else "partially_filled_cancelled"
    elif asserted_fill and rejected:
        # An asserted fill and a rejection with no measurement: ambiguous.
        outcome = "unknown"
    elif asserted_fill:
        # An ASSERTED fill with no measurement. A "partiallyFilled" tag is a
        # partial fill by definition; a plain "filled" tag with no size is
        # treated as a full fill (that is what the exchange asserts).
        outcome = "partially_filled" if "partiallyFilled" in filled else "filled"
    elif rejected:
        outcome = "rejected"
    elif cancelled:
        outcome = "cancelled"
    elif pending:
        outcome = "pending"
    else:
        outcome = "unknown"

    return {
        "outcome": outcome,
        "statuses": tags,
        "order_ids": evidence["order_ids"],
        "reasons": [],
        "filled_sz": filled_sz,
        "total_sz": total_sz,
        "avg_px": evidence["avg_px"],
        "confirmed_execution": confirmed_execution,
        "execution": evidence,
    }


def _bulk_order_ids_from_payload(payload: Any) -> list[Any]:
    """Best-effort order-id extraction from Bulk POST /order responses."""
    out: list[Any] = []

    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            for key in ("orderId", "order_id", "oid", "id"):
                if key in value and value[key] not in (None, ""):
                    out.append(value[key])
            for key in ("orderIds", "order_ids", "oids", "ids"):
                child = value.get(key)
                if isinstance(child, list):
                    for item in child:
                        if item not in (None, ""):
                            out.append(item)
            for child in value.values():
                if isinstance(child, (Mapping, list)):
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(payload)
    deduped: list[Any] = []
    for item in out:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _non_retry_safe_ladder_failure(
    account: str,
    *,
    reason: str,
    accepted_count: int,
    requested_count: int,
    accepted_order_ids: list[Any],
    batch_plan: list[Dict[str, Any]],
    batches: list[Dict[str, Any]],
) -> CanonicalResponse:
    response = make_failure(
        "ladder",
        name,
        account,
        "ORDER_STATUS_UNKNOWN",
        f"{POST_WRITE_STATUS_UNKNOWN_MESSAGE} Detail: {sanitize_error_message(reason)}",
        exchange_reason=sanitize_error_message(reason),
    )
    object.__setattr__(response, "data", {
        "accepted_child_count": accepted_count,
        "requested_order_count": requested_count,
        "accepted_order_ids": list(accepted_order_ids),
        "batch_plan": list(batch_plan),
        "batches": list(batches),
        "status_unknown": True,
        "retry_safe": False,
    })
    return response


def _display_symbol(symbol: Any) -> str:
    text = str(symbol or "").strip()
    if text.upper().endswith("-USD"):
        return text[:-4]
    if text.upper().endswith("-USDC"):
        return text[:-5]
    return text or "UNKNOWN"


def _extract_full_account(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict) and isinstance(item.get("fullAccount"), dict):
                return item["fullAccount"]
        return {}
    if isinstance(payload, dict):
        if isinstance(payload.get("fullAccount"), dict):
            return payload["fullAccount"]
        if isinstance(payload.get("accountSnapshot"), dict):
            return payload["accountSnapshot"]
        if isinstance(payload.get("data"), list):
            return _extract_full_account(payload["data"])
    return {}


def _portfolio_from_account(full_account: Mapping[str, Any]) -> CanonicalPortfolioSummary:
    raw_margin = full_account.get("margin")
    margin: Mapping[str, Any] = raw_margin if isinstance(raw_margin, dict) else {}
    return CanonicalPortfolioSummary(
        account_value=_money(margin.get("totalMargin", margin.get("totalBalance"))),
        withdrawable=_money(margin.get("transferableBalance", margin.get("availableMargin", margin.get("availableBalance")))),
        margin_used=_money(margin.get("marginUsed")),
        total_position_value=_money(margin.get("notional")),
        unit=DEFAULT_UNIT,
    )


def _protection_prices_from_orders(full_account: Mapping[str, Any]) -> Dict[tuple[str, str], Dict[str, Any]]:
    """Derive display TP/SL from Bulk's conditional (trigger book) rows.

    Keyed by (display_symbol, position_side long|short). A take profit above
    the mark protects a long and a stop below it protects a long; a short is
    the mirror.
    """
    raw_rows = full_account.get("openOrders")
    rows: Iterable[Any] = raw_rows if isinstance(raw_rows, list) else []
    buckets: Dict[tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        size = _decimal(row.get("size") if row.get("size") is not None else row.get("originalSize"))
        if size == 0:
            continue
        classification = _classification(str(row.get("orderType") or ""), bool(row.get("reduceOnly")))
        if classification == "range":
            # A native RANGE / OCO order carries BOTH legs in ONE order. It
            # is expanded into its two legs so the position row can show
            # the take profit AND the stop loss - the same expansion the
            # protection management uses.
            for leg in _range_order_legs(row):
                leg_price = leg.get("leg_price")
                if leg_price is None:
                    continue
                leg_side = _range_order_position_side(leg)
                if leg_side is None:
                    continue
                key = (_display_symbol(leg.get("symbol")), leg_side)
                bucket = buckets.setdefault(key, {"tp": [], "sl": []})
                price = _plain_decimal(leg_price)
                if leg.get("leg_bucket") == "tp":
                    bucket["tp"].append(price)
                else:
                    bucket["sl"].append(price)
            continue
        if classification not in {"take_profit", "stop_loss"}:
            continue
        # The resting book's size sign is the TRIGGER LEG, not the position
        # side. The position a conditional protects is identified by the
        # trigger direction together with the action kind:
        #   take profit above -> protects a long    (take profit below -> short)
        #   stop below        -> protects a long    (stop above -> short)
        position_side = _conditional_protected_side(row)
        if position_side is None:
            continue
        key = (_display_symbol(row.get("symbol")), position_side)
        bucket = buckets.setdefault(key, {"tp": [], "sl": []})
        price = _plain_decimal(row.get("price") if row.get("price") is not None else row.get("triggerPrice"))
        if classification == "take_profit":
            bucket["tp"].append(price)
        else:
            bucket["sl"].append(price)
    out: Dict[tuple[str, str], Dict[str, Any]] = {}
    for key, bucket in buckets.items():
        tp_prices = bucket["tp"]
        sl_prices = bucket["sl"]
        entry: Dict[str, Any] = {}
        if tp_prices:
            unique = sorted(set(tp_prices), key=lambda p: _decimal(p))
            entry["tp"] = unique[0] if len(unique) == 1 else "Mixed"
            entry["tp_count"] = len(tp_prices)
        if sl_prices:
            unique = sorted(set(sl_prices), key=lambda p: _decimal(p))
            entry["sl"] = unique[0] if len(unique) == 1 else "Mixed"
            entry["sl_count"] = len(sl_prices)
        if entry:
            out[key] = entry
    return out


def _positions_from_account(full_account: Mapping[str, Any]) -> list[CanonicalPosition]:
    protection = _protection_prices_from_orders(full_account)
    raw_rows = full_account.get("positions")
    rows: Iterable[Any] = raw_rows if isinstance(raw_rows, list) else []
    out: list[CanonicalPosition] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        size = _decimal(row.get("size"))
        if size == 0:
            continue
        symbol_native = str(row.get("symbol") or "").strip()
        side = "long" if size > 0 else "short"
        display = _display_symbol(symbol_native)
        prot = protection.get((display, side), {})
        out.append(
            CanonicalPosition(
                symbol=display,
                side=side,
                size=_plain_decimal(abs(size)),
                entry_price=_plain_decimal(row.get("price")),
                pnl=_plain_decimal(row.get("unrealizedPnl")),
                tp=prot.get("tp"),
                sl=prot.get("sl"),
                tp_count=prot.get("tp_count"),
                sl_count=prot.get("sl_count"),
                exchange_instrument=symbol_native or None,
                mark=_plain_decimal(row.get("fairPrice")) if row.get("fairPrice") is not None else None,
            )
        )
    return out


def _classification(order_type: str, reduce_only: bool) -> str:
    normalized = str(order_type or "").strip().lower()
    if normalized in {"takeprofit", "take_profit", "tp"}:
        return "take_profit"
    if normalized in {"stop", "stoploss", "stop_loss"}:
        return "stop_loss"
    if normalized in {"range", "rng", "oco", "rangeoco"}:
        # A native RANGE / OCO order: ONE order carrying BOTH protection
        # legs (a stop and a take-profit, linked so that firing one cancels
        # the other). It is not a trigger basket and not a single leg.
        return "range"
    if normalized in {"trigger", "trailing"}:
        return "trigger"
    if reduce_only and normalized != "limit":
        return "other"
    return "entry_limit"


def _order_groups_from_account(full_account: Mapping[str, Any]) -> list[CanonicalOrderGroup]:
    raw_rows = full_account.get("openOrders")
    rows: Iterable[Any] = raw_rows if isinstance(raw_rows, list) else []
    buckets: Dict[Tuple[str, str, str, bool], Dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol_native = str(row.get("symbol") or "").strip()
        if not symbol_native:
            continue
        remaining = _decimal(row.get("size", row.get("originalSize")))
        if remaining == 0:
            original = _decimal(row.get("originalSize"))
            remaining = original
        if remaining == 0:
            continue
        side = "buy" if remaining > 0 else "sell"
        reduce_only = bool(row.get("reduceOnly"))
        order_type = str(row.get("orderType") or "limit").strip() or "limit"
        classification = _classification(order_type, reduce_only)
        key = (symbol_native, side, classification, reduce_only)
        bucket = buckets.setdefault(
            key,
            {"count": 0, "size": Decimal("0"), "notional": Decimal("0"), "prices": [], "ids": [], "display_type": order_type.upper()},
        )
        size_abs = abs(remaining)
        price = _decimal(row.get("price"))
        bucket["count"] += 1
        bucket["size"] += size_abs
        bucket["notional"] += size_abs * price
        bucket["prices"].append(price)
        oid = row.get("orderId") or row.get("oid")
        if oid is not None:
            bucket["ids"].append(str(oid))
        if order_type:
            bucket["display_type"] = order_type.upper()

    groups: list[CanonicalOrderGroup] = []
    for (symbol_native, side, classification, reduce_only), bucket in sorted(buckets.items()):
        total_size = bucket["size"]
        prices = bucket["prices"] or [Decimal("0")]
        vwap = bucket["notional"] / total_size if total_size else Decimal("0")
        groups.append(
            CanonicalOrderGroup(
                symbol=_display_symbol(symbol_native),
                side=side,
                order_count=int(bucket["count"]),
                total_size=_plain_decimal(total_size),
                vwap=_plain_decimal(vwap),
                min_price=_plain_decimal(min(prices)),
                max_price=_plain_decimal(max(prices)),
                classification=classification,
                display_type=str(bucket.get("display_type") or "LIMIT"),
                reduce_only=reduce_only,
                order_ids=list(bucket["ids"]),
                exchange_instrument=symbol_native,
            )
        )
    return groups


def _open_order_count(full_account: Mapping[str, Any]) -> int:
    orders = full_account.get("openOrders")
    return len(orders) if isinstance(orders, list) else 0



# ---------------------------------------------------------------------------
# Instruments / market data
# ---------------------------------------------------------------------------

_exchange_info_cache: Dict[str, Tuple[float, list[Dict[str, Any]]]] = {}
_TTL_SECONDS = 60.0


def _exchange_info(credentials: Mapping[str, str]) -> list[Dict[str, Any]]:
    base = str(credentials.get("base_url") or DEFAULT_API_BASE).rstrip("/")
    now = time.time()
    cached = _exchange_info_cache.get(base)
    if cached and now - cached[0] < _TTL_SECONDS:
        return cached[1]
    payload = _get_json(base, "/exchangeInfo")
    rows = payload if isinstance(payload, list) else []
    instruments = [r for r in rows if isinstance(r, dict)]
    _exchange_info_cache[base] = (now, instruments)
    return instruments


def _norm_symbol_text(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _instrument_candidates(credentials: Mapping[str, str], requested: str) -> list[Dict[str, Any]]:
    req = _norm_symbol_text(requested)
    if not req:
        return []
    out: list[tuple[int, Dict[str, Any]]] = []
    for row in _exchange_info(credentials):
        sym = str(row.get("symbol") or "").strip()
        if not sym:
            continue
        base = str(row.get("baseAsset") or "").strip()
        quote = str(row.get("quoteAsset") or "").strip()
        keys = {_norm_symbol_text(sym), _norm_symbol_text(base), _norm_symbol_text(base + quote)}
        score = 0
        if req in keys:
            score = 100
        elif any(req in k or k in req for k in keys if k):
            score = 70
        elif req and any(k.startswith(req) or req.startswith(k) for k in keys if k):
            score = 50
        if score:
            item = _instrument_entry(row)
            item["score"] = score
            out.append((score, item))
    out.sort(key=lambda x: (-x[0], str(x[1].get("symbol") or "")))
    return [x[1] for x in out]


def _instrument_entry(row: Mapping[str, Any]) -> Dict[str, Any]:
    sym = str(row.get("symbol") or "").strip()
    base = str(row.get("baseAsset") or "").strip()
    quote = str(row.get("quoteAsset") or "").strip()
    return {
        "symbol": sym,
        "instrument": sym,
        "base": base,
        "quote": quote,
        "display_name": f"{sym} ({base}/{quote})" if base and quote else sym,
        "price_increment": str(row.get("tickSize") or ""),
        "size_increment": str(row.get("lotSize") or ""),
        "minimum_size": str(row.get("lotSize") or ""),
        "min_notional": str(row.get("minNotional") or ""),
        "status": str(row.get("status") or ""),
    }


def _find_market(credentials: Mapping[str, str], requested: Any) -> Dict[str, Any]:
    text = str(requested or "").strip()
    if not text:
        raise ValueError("INSTRUMENT_NOT_FOUND")
    candidates = _instrument_candidates(credentials, text)
    if candidates:
        sym = str(candidates[0].get("symbol") or "").strip()
        for row in _exchange_info(credentials):
            if str(row.get("symbol") or "").strip().upper() == sym.upper():
                return row
    native = _native_symbol(text)
    for row in _exchange_info(credentials):
        if str(row.get("symbol") or "").strip().upper() == native.upper():
            return row
    raise ValueError("INSTRUMENT_NOT_FOUND")


def _ticker(credentials: Mapping[str, str], symbol: str) -> Dict[str, Any]:
    payload = _get_json(str(credentials.get("base_url") or DEFAULT_API_BASE), f"/ticker/{urllib.parse.quote(symbol, safe='')}")
    return payload if isinstance(payload, dict) else {}


def _price_from_ticker(payload: Mapping[str, Any]) -> Optional[str]:
    for key in ("markPrice", "lastPrice", "price", "oraclePrice"):
        if payload.get(key) is not None:
            return _plain_decimal(payload.get(key))
    return None


def _list_instruments(credentials: Mapping[str, str], account: str) -> CanonicalResponse:
    instruments = [_instrument_entry(row) for row in _exchange_info(credentials)]
    return make_success("list_instruments", name, account, data={"instruments": instruments})


def _resolve_instrument(credentials: Mapping[str, str], account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or request.get("query") or "").strip()
    try:
        row = _find_market(credentials, requested)
    except ValueError:
        cands = _instrument_candidates(credentials, requested)[:5]
        return make_failure(
            "resolve_instrument", name, account, "INSTRUMENT_NOT_FOUND",
            f"Bulk instrument not found: {requested}",
            exchange_reason=None,
        ) if not cands else make_failure(
            "resolve_instrument", name, account, "INSTRUMENT_NOT_FOUND",
            f"Bulk instrument not found: {requested}",
            exchange_reason=None,
        )
    entry = _instrument_entry(row)
    sym = entry["symbol"]
    inst = CanonicalInstrument(
        requested_symbol=requested,
        symbol=sym,
        display_name=entry["display_name"],
        price_increment=entry.get("price_increment") or None,
        size_increment=entry.get("size_increment") or None,
        minimum_size=entry.get("minimum_size") or None,
    )
    price = None
    try:
        price = _price_from_ticker(_ticker(credentials, sym))
    except Exception:
        price = None
    data = dict(entry)
    if price:
        data["price"] = price
    return make_success("resolve_instrument", name, account, instrument=inst, data=data)


def _market_price(credentials: Mapping[str, str], account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    requested = str(request.get("symbol") or request.get("query") or "").strip()
    row = _find_market(credentials, requested)
    sym = str(row.get("symbol") or "").strip()
    tick = _ticker(credentials, sym)
    price = _price_from_ticker(tick)
    if not price:
        return make_failure("market_price", name, account, "PRICE_UNAVAILABLE", f"Bulk price unavailable for {sym}")
    mp = CanonicalMarketPrice(
        requested_symbol=requested,
        market=sym,
        mark_price=price,
        oracle_price=_plain_decimal(tick.get("oraclePrice")) if tick.get("oraclePrice") is not None else None,
        last_external_price=_plain_decimal(tick.get("lastPrice")) if tick.get("lastPrice") is not None else price,
        price=price,
    )
    return make_success("market_price", name, account, market_price=mp, data={"symbol": sym, "price": price, "mark_price": price})


# ---------------------------------------------------------------------------
# Bulk signing / trading helpers
# ---------------------------------------------------------------------------

def _domain_byte(credentials: Mapping[str, str]) -> int:
    configured = str(credentials.get("signature_domain") or "").strip().lower()
    if configured in {"1", "mainnet", "main"}:
        return 1
    if configured in {"2", "testnet", "test"}:
        return 2
    if configured in {"3", "devnet", "dev"}:
        return 3
    base = str(credentials.get("base_url") or DEFAULT_API_BASE).lower()
    if "exchange-api.bulk.trade" in base:
        return 2
    return 1


def _b58decode(value: str) -> bytes:
    import base58  # type: ignore
    raw = base58.b58decode(str(value or ""))
    if len(raw) != 32:
        raise ValueError("Bulk public key/order id must decode to 32 bytes")
    return raw


def _b58encode(value: bytes) -> str:
    import base58  # type: ignore
    return base58.b58encode(value).decode("ascii")


def _write_string(value: str) -> bytes:
    raw = str(value).encode("utf-8")
    return struct.pack("<Q", len(raw)) + raw


def _write_bool(value: bool) -> bytes:
    return b"\x01" if value else b"\x00"


def _write_scaled(value: Any) -> bytes:
    scaled = int((_decimal(value) * Decimal("100000000")).to_integral_value(rounding=ROUND_HALF_UP))
    if scaled < 0:
        raise ValueError("Bulk scaled numeric field cannot be negative")
    return struct.pack("<Q", scaled)


def _write_scaled_option(value: Any) -> bytes:
    """Option<scaled f64>: 1-byte tag (0=None, 1=Some) + u64 LE when Some."""
    if value is None:
        return b"\x00"
    return b"\x01" + _write_scaled(value)


def _write_option_commission(row: Mapping[str, Any]) -> bytes:
    """Optional builderCode: absent contributes no bytes, present is
    tag(1) + recipient pubkey(32) + fee bps(u8)."""
    code = row.get("builderCode")
    if not isinstance(code, Mapping):
        return b"\x00"
    recipient = str(code.get("to") or "").strip()
    if not recipient:
        return b"\x00"
    fee = int(code.get("fee") or 0)
    if fee < 1 or fee > 15:
        raise ValueError("Bulk builder-code fee must be 1..=15 bps")
    return b"\x01" + _b58decode(recipient) + struct.pack("<B", fee)


def _write_conditional_action(discriminant: int, row: Mapping[str, Any],
                              arity: Mapping[str, int]) -> bytes:
    """Encode a conditional action (``st``=5 / ``tp``=6) for one layout.

    Canonical wincode, with the trailing fields governed by the layout's
    conditional arity (the official SDK's own numbers):

        disc u32 LE | symbol (u64 len + utf8) | d u8 | size u64 scaled
        | threshold u64 scaled | limit Option<scaled> | iso u8
        | [commission Option]        when arity >= 7
        | [slippage Option<scaled>]  when arity == 8

    ``d`` is the TRIGGER DIRECTION (true = at/above the threshold, false =
    at/below). The official SDK calls this field ``is_buy``, which is
    misleading: Bulk gives each action type its own meaning for ``d`` and
    for ``st``/``tp`` it selects the trigger direction. The exchange executes
    a fired conditional as a reduce-only close against the position, so the
    executed side is always protective.

    A conditional that is already satisfied when it is submitted fires
    immediately and is then cancelled as IOC, so the trigger price must be
    placed on the side of the market that has not been reached yet.
    """
    symbol = str(row.get("c") or "").strip()
    if not symbol:
        raise ValueError("Bulk conditional action requires a symbol")
    size = _write_scaled(row.get("sz"))
    threshold = _write_scaled(row.get("tr"))
    limit = row.get("lim")
    limit_bytes = b"\x00" if limit is None else b"\x01" + _write_scaled(limit)
    body = [
        struct.pack("<I", discriminant),
        _write_string(symbol),
        _write_bool(bool(row.get("d"))),
        size,
        threshold,
        limit_bytes,
        _write_bool(bool(row.get("i", False))),
    ]
    cond_arity = int(arity.get("conditional", 6))
    if cond_arity >= 7:
        body.append(_write_option_commission(row))
    if cond_arity == 8:
        slippage = row.get("slippage")
        body.append(b"\x00" if slippage is None else b"\x01" + _write_scaled(slippage))
    return b"".join(body)


def _encode_action(action: Mapping[str, Any],
                   arity: Optional[Mapping[str, int]] = None) -> bytes:
    """Encode one action for the given signing layout.

    ``arity`` is the layout's arity table (``market`` / ``limit`` /
    ``conditional`` field counts). When omitted the v12 arities are used,
    which is what the legacy call sites expect.

    The per-layout field counts follow the official bulk-keychain SDK:

      market    tuple: symbol, is_buy, size, reduce_only, iso
                       [+ commission Option]                when arity >= 6
                       [+ slippage Option]                  when arity == 7
      limit     struct: symbol, is_buy, price, size, tif, reduce_only, iso
                       [+ commission Option]                when arity == 8
      stop / tp tuple: symbol, d, size, threshold, limit Option, iso
                       [+ commission Option]                when arity >= 7
                       [+ slippage Option]                  when arity == 8
    """
    if arity is None:
        arity = _SIGNING_LAYOUT_ARITY[_SIGNING_LAYOUT_V12]
    if "m" in action:
        row = action["m"]
        body = [
            struct.pack("<I", 0), _write_string(row["c"]), _write_bool(bool(row["b"])),
            _write_scaled(row["sz"]), _write_bool(bool(row.get("r", False))),
            _write_bool(bool(row.get("i", False))),
        ]
        market_arity = int(arity.get("market", 7))
        if market_arity >= 6:
            body.append(_write_option_commission(row))
        if market_arity == 7:
            body.append(b"\x00" if row.get("slippage") is None else b"\x01" + _write_scaled(row.get("slippage")))
        return b"".join(body)
    if "l" in action:
        row = action["l"]
        tif_map = {"GTC": 0, "IOC": 1, "ALO": 2, "ALO_SLIDE": 3, "ALO_JOIN": 4}
        tif = tif_map.get(str(row.get("tif") or "GTC").upper())
        if tif is None:
            raise ValueError("Unsupported Bulk time-in-force")
        body = [
            struct.pack("<I", 1), _write_string(row["c"]), _write_bool(bool(row["b"])),
            _write_scaled(row["px"]), _write_scaled(row["sz"]), struct.pack("<I", tif),
            _write_bool(bool(row.get("r", False))), _write_bool(bool(row.get("i", False))),
        ]
        if int(arity.get("limit", 8)) == 8:
            body.append(_write_option_commission(row))
        return b"".join(body)
    if "st" in action:
        return _write_conditional_action(5, action["st"], arity)
    if "tp" in action:
        return _write_conditional_action(6, action["tp"], arity)
    if "rng" in action:
        return _write_range_action(7, action["rng"], arity)
    # NOTE: there is deliberately NO `mod` (modify order) encoder here.
    #
    # The `mod` action exists in the protocol and in the official SDK (action
    # discriminant 2, ``TxModifyOrder { order_id, symbol, amount }``, with
    # ``amount`` a RAW IEEE754 f64 - not the fixed-point integer the other
    # size fields use). Its signed bytes were proved byte-identical to the
    # official WASM signer's.
    #
    # AND YET THE NODE REJECTS IT. Measured on Bulk testnet on 2026-11-29:
    # a `mod` against a real resting order was answered "bad signature" under
    # BOTH the v12 framing and the legacy (versionless) framing - and the
    # OFFICIAL SDK's own envelope, signed by the official WASM signer and
    # posted unchanged, was rejected the same way. The node does not accept
    # the `mod` action at all, so it cannot be used to resize a resting
    # order or a conditional.
    #
    # The consequence for this agent: resizing a protection is done with a
    # VERIFIED cancel-and-replace, never with `mod`.
    if "cx" in action:
        row = action["cx"]
        return b"".join([struct.pack("<I", 3), _write_string(row["c"]), _b58decode(str(row["oid"]))])
    if "cxa" in action:
        row = action["cxa"]
        symbols = list(row.get("c") or [])
        return b"".join([struct.pack("<I", 4), struct.pack("<Q", len(symbols)), *[_write_string(s) for s in symbols]])
    raise ValueError("Unsupported Bulk action for signing")


def _sign_transaction(
    credentials: Mapping[str, str],
    actions: list[Mapping[str, Any]],
    nonce: Optional[int] = None,
    version: Any = _VERSION_UNSET,
) -> Dict[str, Any]:
    from nacl.signing import SigningKey  # type: ignore
    import base58  # type: ignore

    account_pubkey = str(credentials.get("account_pubkey") or "")
    account_bytes = _b58decode(account_pubkey)
    secret_raw = base58.b58decode(str(credentials.get("agent_private_key") or ""))
    if len(secret_raw) == 64:
        seed = secret_raw[:32]
    elif len(secret_raw) == 32:
        seed = secret_raw
    else:
        raise ValueError("Bulk agent private key must be a 32-byte seed or 64-byte keypair encoded as base58")
    signing_key = SigningKey(seed)
    derived_signer = _b58encode(bytes(signing_key.verify_key))
    configured_signer = str(credentials.get("agent_public_key") or "").strip()
    signer_pubkey = configured_signer or derived_signer
    if configured_signer and configured_signer != derived_signer:
        raise ValueError("Configured Bulk agent public key does not match the private key")
    tx_nonce = int(nonce if nonce is not None else time.time_ns())

    # ------------------------------------------------------------------
    # Pick ONE layout for the whole batch, then couple everything to it.
    # ------------------------------------------------------------------
    # The layout decides the batch prefix, the per-action field arities and
    # the JSON envelope together. Mixing them (for example the v12 body with
    # the versionless prefix) produces bytes that exist in no published
    # layout and no SDK release - which is exactly what mainnet rejects with
    # "bad signature".
    generation = _signing_generation_for(credentials)
    layout = _select_signing_layout(actions, generation)

    # A per-account pin overrides the negotiated layout:
    #   BULK_<ALIAS>_TRANSACTION_VERSION=11 / none / versionless -> Legacy
    #   BULK_<ALIAS>_TRANSACTION_VERSION=12                     -> v12
    # The pin applies to the WHOLE batch, exactly like the layout it replaces.
    if version is not _VERSION_UNSET:
        layout = (_SIGNING_LAYOUT_V12 if version is not None and int(version) == 12
                  else _SIGNING_LAYOUT_LEGACY)
    else:
        override = str((credentials or {}).get("transaction_version") or "").strip().lower()
        if override:
            if override in {"none", "versionless", "legacy", "v11", "11"}:
                layout = _SIGNING_LAYOUT_LEGACY
            else:
                try:
                    if int(override) == 12:
                        layout = _SIGNING_LAYOUT_V12
                    else:
                        layout = _SIGNING_LAYOUT_LEGACY
                except ValueError:
                    pass

    arity = _signing_layout_arity(layout)
    prefix = _signing_layout_prefix(layout)
    envelope_version = _signing_layout_envelope_version(layout)

    message = b"".join([
        prefix,
        struct.pack("<Q", len(actions)),
        *[_encode_action(a, arity) for a in actions],
        struct.pack("<Q", tx_nonce),
        account_bytes,
        bytes([_domain_byte(credentials)]),
    ])
    signature = signing_key.sign(message).signature
    envelope: Dict[str, Any] = {}
    # The node selects its transaction parser from this field: absent (or 11)
    # means the legacy framing, 12 means the v12 framing. The two are
    # mutually exclusive, so the field and the signed bytes must agree.
    #
    # The field MUST come first in the JSON object: Bulk deserializes the
    # envelope as a struct and rejects "version must precede actions".
    if envelope_version is not None:
        envelope["version"] = envelope_version
    envelope.update({
        "actions": [dict(a) for a in actions],
        "nonce": str(tx_nonce),
        "account": account_pubkey,
        "signer": signer_pubkey,
        "signature": _b58encode(signature),
    })
    return envelope


def _transaction_error_message(payload: Any) -> Optional[str]:
    """Return the node's transaction-level error message, if any.

    Bulk answers a signature/authorisation failure as HTTP 200 with
    ``status: "error"`` and ``statuses: [{"error": {"message": "..."}}]``.
    Such a response means the signed bytes never reached order admission, so
    NO order was created - it is safe to retry with a different framing.
    """
    if not isinstance(payload, Mapping):
        return None
    if str(payload.get("status") or "").lower() != "error":
        return None
    found: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, inner in value.items():
                if key == "error" and isinstance(inner, Mapping):
                    msg = inner.get("message") or inner.get("reason")
                    if msg:
                        found.append(str(msg))
                visit(inner)
        elif isinstance(value, list):
            for inner in value:
                visit(inner)

    visit(payload)
    return "; ".join(dict.fromkeys(found)) or None


def _is_signature_error(message: Optional[str]) -> bool:
    if not message:
        return False
    lowered = str(message).lower()
    return any(marker in lowered for marker in _SIGNATURE_ERROR_MESSAGES)


def _submit_order(credentials: Mapping[str, str], actions: list[Mapping[str, Any]]) -> Dict[str, Any]:
    """Sign and submit one Bulk transaction.

    The signing LAYOUT is negotiated per transaction from the actions in it
    (the official SDK v0.1.31 rule), and the endpoint selects which SDK
    generation is emulated: mainnet negotiates, testnet always signs v12.

    When the node refuses the signed bytes the node's own message is surfaced
    verbatim - the rejection reason is never swallowed or replaced with a
    generic text, and the transaction is NEVER re-signed with another layout.
    """
    base = str(credentials.get("base_url") or DEFAULT_API_BASE)
    signed = _sign_transaction(credentials, actions)
    layout = _select_signing_layout(
        actions, _signing_generation_for(credentials))
    payload = _post_json(base, "/order", signed)

    message = _transaction_error_message(payload)
    if _is_signature_error(message):
        # The node refused the signed bytes. Surface the exact reason; the
        # layout is a deliberate per-transaction decision, so it is never
        # silently switched behind the operator's back.
        logger.warning(
            "Bulk transaction rejected by the node: %s (layout=%s, endpoint=%s)",
            message,
            layout,
            base,
        )
        return {
            "status": "error",
            "response": {
                "type": "order",
                "data": {"statuses": [{"error": {"message": message}}]},
            },
        }
    return payload if isinstance(payload, dict) else {"response": payload}


# Records the framing an endpoint verified, for diagnostics only.
_TRANSACTION_VERSION_CACHE: Dict[str, Optional[int]] = {}


def _remember_transaction_version(credentials: Mapping[str, str], version: Optional[int]) -> None:
    """Record the framing an endpoint verified (kept for diagnostics)."""
    key = str((credentials or {}).get("base_url") or DEFAULT_API_BASE)
    _TRANSACTION_VERSION_CACHE[key] = version


def _native_symbol(symbol: Any) -> str:
    text = str(symbol or "").strip().upper().replace("/", "-")
    if not text:
        raise ValueError("MISSING_SYMBOL")
    if "-" not in text:
        text = f"{text}-USD"
    return text


def _live_account(credentials: Mapping[str, str]) -> Dict[str, Any]:
    return _extract_full_account(_account_query(credentials, "fullAccount"))


def _is_conditional_protection_order(row: Mapping[str, Any]) -> bool:
    """True when the row is a resting CONDITIONAL protection order.

    Bulk keeps TP/SL (and range/trigger) orders on a separate trigger book,
    but reports them in ``openOrders`` with an ``orderType`` of ``takeProfit``,
    ``stop``, ``range`` or ``trigger`` and a populated ``trigger`` block.

    These are PROTECTION, not a close in flight. They must never be counted
    as a pending position close: on the trigger book the stored size sign
    reflects the TRIGGER LEG, not the close side, so a stop-loss resting
    below a long position looks exactly like a "sell" order - which is the
    close side for that long.
    """
    classification = _classification(
        str(row.get("orderType") or ""), bool(row.get("reduceOnly")))
    return classification in {"take_profit", "stop_loss", "trigger", "range"}


def _pending_close_orders(
    full_account: Mapping[str, Any],
    native: str,
    close_side: str,
    isolated: bool,
) -> list[Dict[str, Any]]:
    """Reduce-only orders that represent a close already in flight.

    A genuine pending close is an ordinary reduce-only order on the main
    book - in practice a reduce-only LIMIT that closes the position.

    CONDITIONAL PROTECTION ORDERS ARE EXCLUDED. On Bulk's trigger book the
    size sign reflects the trigger leg (above = positive, below = negative),
    not the close side, so deriving the side from the sign makes a
    stop-loss resting below a long position look like a "sell" order - the
    close side for that long. Counting it as a pending close made the agent
    refuse a legitimate manual close with ``CLOSE_IN_PROGRESS``.

    The guard still keeps its job: a real reduce-only close order in the
    same market and lane is still detected and still blocks a duplicate.
    """
    out: list[Dict[str, Any]] = []
    for row in _orders_for(full_account, native, close_side):
        if not bool(row.get("reduceOnly")):
            continue
        if bool(row.get("iso", False)) != isolated:
            continue
        if _is_conditional_protection_order(row):
            continue
        out.append(row)
    return out


def _orders_for(full_account: Mapping[str, Any], native: str, side: Optional[str] = None) -> list[Dict[str, Any]]:
    raw = full_account.get("openOrders")
    rows = raw if isinstance(raw, list) else []
    out: list[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or str(row.get("symbol") or "").upper() != native.upper():
            continue
        size = _decimal(row.get("size", row.get("originalSize")))
        row_side = "buy" if size > 0 else "sell"
        if side and row_side != side:
            continue
        out.append(row)
    return out


def _extract_status(payload: Mapping[str, Any]) -> str:
    status = payload.get("status") or payload.get("type") or ""
    if isinstance(payload.get("response"), dict):
        status = payload["response"].get("type") or status
    return str(status or "")


def _new_order(credentials: Mapping[str, str], account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    row = _find_market(credentials, request.get("symbol"))
    symbol = str(row.get("symbol") or "").strip()
    side = str(request.get("side") or "").strip().lower()
    if side not in {"buy", "sell"}:
        return make_failure("new_order", name, account, "INVALID_SIDE", "Side must be buy or sell.")
    order_type = str(request.get("order_type") or "limit").strip().lower()
    volume = _decimal(request.get("volume") or request.get("size"))
    price = _decimal(request.get("price"))
    if volume <= 0 or (order_type == "limit" and price <= 0):
        return make_failure("new_order", name, account, "INVALID_REQUEST", "Positive volume and price are required.")
    if order_type not in {"limit", "market"}:
        return make_failure("new_order", name, account, "UNSUPPORTED_ORDER_TYPE", "Bulk adapter supports limit and market orders only.")
    action: Dict[str, Any]
    if order_type == "market":
        action = {"m": {"c": symbol, "b": side == "buy", "sz": float(volume), "r": bool(request.get("reduce_only", False)), "i": bool(request.get("isolated", False))}}
        submitted_price = "0"
    else:
        action = {"l": {"c": symbol, "b": side == "buy", "px": float(price), "sz": float(volume), "tif": "GTC", "r": bool(request.get("reduce_only", False)), "i": bool(request.get("isolated", False))}}
        submitted_price = _plain_decimal(price)
    try:
        payload = _submit_order(credentials, [action])
    except Exception as exc:  # noqa: BLE001
        if _is_rate_limit_error(exc):
            result = CanonicalOrderResult(
                symbol=_display_symbol(symbol), side=side, order_type=order_type,
                requested_volume=_plain_decimal(volume), requested_price=_plain_decimal(price),
                submitted_volume="0", submitted_price=submitted_price,
                verified=False, status="rate_limited",
            )
            return make_failure("new_order", name, account, "BULK_RATE_LIMITED", "Bulk rate-limited the order transaction; wait briefly and try again.", order=result)
        raise
    text = json.dumps(payload, sort_keys=True)
    ok = '"status": "ok"' in text or "resting" in text or "filled" in text or "working" in text or str(payload.get("status", "")).lower() == "ok"
    time.sleep(0.75)
    verification_error = None
    try:
        after = _live_account(credentials)
        live_orders = _orders_for(after, symbol, side)
    except Exception as exc:  # noqa: BLE001
        verification_error = sanitize_error_message(str(exc))
        live_orders = []
    verified = bool(live_orders) if order_type == "limit" else ok
    exchange_order_id = None
    for row in live_orders:
        exchange_order_id = row.get("orderId") or row.get("oid")
        break
    result = CanonicalOrderResult(
        symbol=_display_symbol(symbol), side=side, order_type=order_type,
        requested_volume=_plain_decimal(volume), requested_price=_plain_decimal(price),
        submitted_volume=_plain_decimal(volume), submitted_price=submitted_price,
        verified=verified, status="success" if verified else ("submitted" if ok else "failed"),
        exchange_order_id=exchange_order_id,
    )
    if ok:
        data: Dict[str, Any] = {"bulk_status": _extract_status(payload)}
        if verification_error:
            data["verification_error"] = verification_error
            data["verification_delayed"] = True
        return make_success("new_order", name, account, order=result, data=data)
    return make_failure("new_order", name, account, "ORDER_FAILED", _redact(text[:500], credentials), order=result)



def _quantize_down(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    units = (value / step).to_integral_value(rounding=ROUND_DOWN)
    return units * step


def _ladder_children(request: Mapping[str, Any], row: Mapping[str, Any]) -> list[tuple[Decimal, Decimal]]:
    count = int(_decimal(request.get("order_count")))
    total = _decimal(request.get("total_volume"))
    start = _decimal(request.get("start_price"))
    end = _decimal(request.get("end_price"))
    if count <= 0 or total <= 0 or start <= 0 or end <= 0:
        raise ValueError("INVALID_LADDER_REQUEST")
    tick = _decimal(row.get("tickSize"), "0")
    lot = _decimal(row.get("lotSize"), "0")
    prices = []
    if count == 1:
        prices = [start]
    else:
        prices = [start + (end - start) * Decimal(i) / Decimal(count - 1) for i in range(count)]
    prices = [_quantize_down(p, tick) if tick > 0 else p for p in prices]
    distribution = str(request.get("distribution") or "uniform").strip().lower()
    if distribution == "half_gaussian" and count > 1:
        import math
        weights = [Decimal(str(math.exp(-(float(Decimal("3") * Decimal(count - 1 - i) / Decimal(count - 1)) ** 2) / 2))) for i in range(count)]
    else:
        weights = [Decimal("1")] * count
    total_weight = sum(weights)
    sizes = [total * w / total_weight for w in weights]
    sizes = [_quantize_down(sz, lot) if lot > 0 else sz for sz in sizes]
    children = [(p, sz) for p, sz in zip(prices, sizes) if p > 0 and sz > 0]
    if not children:
        raise ValueError("INVALID_LADDER_REQUEST")
    return children


def _chunk_list(items: list[Any], size: int) -> list[list[Any]]:
    if size <= 0:
        raise ValueError("batch size must be positive")
    return [items[i : i + size] for i in range(0, len(items), size)]


def _payload_ok(payload: Any) -> bool:
    text = json.dumps(payload, sort_keys=True) if not isinstance(payload, str) else payload
    if not isinstance(payload, Mapping):
        return "resting" in text or '"status": "ok"' in text
    status = str(payload.get("status", "")).lower()
    return status == "ok" or '"status": "ok"' in text or "resting" in text or "working" in text or "filled" in text


def _ladder(credentials: Mapping[str, str], account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    row = _find_market(credentials, request.get("symbol"))
    symbol = str(row.get("symbol") or "").strip()
    side = str(request.get("side") or "").strip().lower()
    if side not in {"buy", "sell"}:
        return make_failure("ladder", name, account, "INVALID_SIDE", "Side must be buy or sell.")
    try:
        children = _ladder_children(request, row)
    except Exception as exc:  # noqa: BLE001
        return make_failure("ladder", name, account, "INVALID_LADDER_REQUEST", sanitize_error_message(str(exc)))
    actions = [
        {"l": {"c": symbol, "b": side == "buy", "px": float(price), "sz": float(size), "tif": "GTC", "r": False, "i": False}}
        for price, size in children
    ]
    requested = int(_decimal(request.get("order_count")))
    action_batches = _chunk_list(actions, LADDER_BATCH_SIZE)
    child_batches = _chunk_list(children, LADDER_BATCH_SIZE)
    batch_plan = [{"index": i, "size": len(batch)} for i, batch in enumerate(action_batches)]
    batches: list[Dict[str, Any]] = []
    t0 = time.monotonic()
    total_batches = len(action_batches)
    placed_so_far = 0
    accepted_actions = 0
    accepted_volume = Decimal("0")
    accepted_order_ids: list[Any] = []
    first_error: Optional[str] = None
    rate_limited = False
    last_payload: Any = None
    _emit_progress_entry(request,
        status="submitting", placed=0, total=len(children),
        symbol=symbol,
        submission_mode="batch",
        unsubmitted=len(children),
        elapsed_seconds=0.0,
    )

    for batch_index, (batch_actions, batch_children) in enumerate(zip(action_batches, child_batches)):
        batch_meta: Dict[str, Any] = {
            "index": batch_index,
            "requested": len(batch_actions),
            "ok": False,
            "accepted": 0,
        }
        try:
            payload = _submit_order_with_retries(
                credentials,
                batch_actions,
                max_retries=LADDER_BATCH_MAX_RETRIES,
                base_sleep=LADDER_BATCH_RETRY_BASE_SECONDS,
                label="ladder",
                batch_index=batch_index,
            )
            last_payload = payload
            ok = _payload_ok(payload)
            batch_meta["ok"] = ok
            batch_meta["bulk_status"] = _extract_status(payload) if isinstance(payload, Mapping) else None
            if ok:
                order_ids = _bulk_order_ids_from_payload(payload)
                accepted_order_ids.extend(order_ids)
                accepted_actions += len(batch_actions)
                accepted_volume += sum((sz for _p, sz in batch_children), Decimal("0"))
                batch_meta["accepted"] = len(batch_actions)
                if order_ids:
                    batch_meta["order_ids"] = order_ids
            else:
                text = json.dumps(payload, sort_keys=True)[:300]
                batch_meta["error"] = _redact(text, credentials)
                if first_error is None:
                    first_error = batch_meta["error"]
        except Exception as exc:  # noqa: BLE001
            err = sanitize_error_message(str(exc))
            batch_meta["error"] = _redact(err, credentials)
            if _is_rate_limit_error(exc):
                rate_limited = True
                batch_meta["rate_limited"] = True
                if first_error is None:
                    first_error = (
                        f"Bulk rate-limited ladder batch {batch_index + 1}/{len(action_batches)} "
                        f"after {LADDER_BATCH_MAX_RETRIES} retries; "
                        f"{accepted_actions}/{len(children)} children already resting."
                    )
                batches.append(batch_meta)
                logger.warning(
                    "Bulk ladder stopped after rate-limit on batch %s/%s (accepted=%s/%s)",
                    batch_index + 1,
                    len(action_batches),
                    accepted_actions,
                    len(children),
                )
                break
            if _is_ambiguous_submission_error(exc):
                batch_meta["status_unknown"] = True
                batches.append(batch_meta)
                return _non_retry_safe_ladder_failure(
                    account,
                    reason=err,
                    accepted_count=accepted_actions,
                    requested_count=requested,
                    accepted_order_ids=accepted_order_ids,
                    batch_plan=batch_plan,
                    batches=batches,
                )
            if first_error is None:
                first_error = batch_meta["error"]
            batches.append(batch_meta)
            break
        batches.append(batch_meta)
        placed_so_far += len(batch_children)
        try:
            _emit_progress_entry(request,
                status="acknowledged",
                placed=placed_so_far,
                total=len(children),
                symbol=symbol,
                submission_mode="batch",
                batch=batch_index + 1,
                total_batches=total_batches,
                child_start=placed_so_far - len(batch_children) + 1,
                child_end=placed_so_far,
                accepted=batch_meta.get("accepted", 0),
                accepted_volume=str(accepted_volume),
                unsubmitted=len(children) - placed_so_far,
                elapsed_seconds=max(0.0, time.monotonic() - t0),
            )
        except Exception:
            pass
        if not batch_meta["ok"]:
            break
        if batch_index + 1 < len(action_batches):
            time.sleep(LADDER_BATCH_PAUSE_SECONDS)

    planned_volume = sum((sz for _p, sz in children), Decimal("0"))
    requested_volume = _plain_decimal(request.get("total_volume"))
    if accepted_actions == 0 and rate_limited:
        result = CanonicalLadderResult(
            symbol=_display_symbol(symbol),
            side=side,
            distribution=str(request.get("distribution") or "uniform"),
            requested_order_count=requested,
            submitted_order_count=0,
            requested_volume=requested_volume,
            submitted_volume="0",
            batch_count=len(batches),
            verified=False,
            partial=False,
            status="rate_limited",
            accepted_child_count=0,
            rate_limited=True,
            exchange_reason=first_error,
            batches=batches,
        )
        response = make_failure(
            "ladder",
            name,
            account,
            "BULK_RATE_LIMITED",
            first_error or "Bulk rate-limited the ladder batch transaction; wait briefly and try again.",
            ladder=result,
        )
        object.__setattr__(response, "data", {
            "requested": requested,
            "succeeded": 0,
            "failed": len(children),
            "batch_size": LADDER_BATCH_SIZE,
            "batch_count": len(batches),
            "batch_plan": batch_plan,
            "batches": batches,
            "rate_limited": True,
            "batch_pause_seconds": LADDER_BATCH_PAUSE_SECONDS,
            "batch_max_retries": LADDER_BATCH_MAX_RETRIES,
        })
        return response

    verification_error = None
    submitted = accepted_actions
    verified = False
    if accepted_actions > 0:
        time.sleep(1.0)
        try:
            after = _live_account(credentials)
            live_orders = _orders_for(after, symbol, side)
            submitted = len(live_orders)
            verified = submitted >= min(len(children), accepted_actions, requested) and accepted_actions >= len(children)
        except Exception as exc:  # noqa: BLE001
            verification_error = sanitize_error_message(str(exc))
            submitted = accepted_actions
            verified = False

    partial = accepted_actions > 0 and (accepted_actions < len(children) or not verified)
    if verified and accepted_actions >= len(children):
        status = "success"
    elif accepted_actions > 0 and verification_error:
        status = "submitted"
    elif accepted_actions > 0:
        status = "partial" if accepted_actions < len(children) or rate_limited else "submitted"
    else:
        status = "failed"

    try:
        result = CanonicalLadderResult(
            symbol=_display_symbol(symbol),
            side=side,
            distribution=str(request.get("distribution") or "uniform"),
            requested_order_count=requested,
            submitted_order_count=submitted,
            requested_volume=requested_volume,
            submitted_volume=_plain_decimal(accepted_volume if accepted_actions else planned_volume if status != "failed" else "0"),
            batch_count=len(batches),
            verified=verified,
            partial=partial or (not verified and accepted_actions > 0),
            status=status,
            accepted_child_count=accepted_actions,
            omitted_order_count=max(0, len(children) - accepted_actions),
            child_order_ids=list(accepted_order_ids) or None,
            rate_limited=True if rate_limited else (_is_rate_limit_error(RuntimeError(verification_error)) if verification_error else None),
            exchange_reason=first_error or verification_error,
            batches=batches,
        )
    except Exception as exc:  # noqa: BLE001
        _emit_progress_entry(request,
            status="complete", placed=accepted_actions, total=len(children),
            symbol=symbol,
            submission_mode="batch",
            accepted=accepted_actions,
            accepted_volume=str(accepted_volume),
            elapsed_seconds=max(0.0, time.monotonic() - t0),
            milestone=True,
        )
        if accepted_actions > 0:
            return _non_retry_safe_ladder_failure(
                account,
                reason=str(exc),
                accepted_count=accepted_actions,
                requested_count=requested,
                accepted_order_ids=accepted_order_ids,
                batch_plan=batch_plan,
                batches=batches,
            )
        raise
    _emit_progress_entry(request,
        status="complete", placed=accepted_actions, total=len(children),
        symbol=symbol,
        submission_mode="batch",
        accepted=accepted_actions,
        accepted_volume=str(accepted_volume),
        elapsed_seconds=max(0.0, time.monotonic() - t0),
        milestone=True,
    )
    data: Dict[str, Any] = {
        "requested": requested,
        "succeeded": accepted_actions,
        "failed": max(0, len(children) - accepted_actions),
        "batch_size": LADDER_BATCH_SIZE,
        "batch_count": len(batches),
        "batch_plan": batch_plan,
        "accepted_order_ids": list(accepted_order_ids),
        "batches": batches,
        "rate_limited": bool(rate_limited),
        "batch_pause_seconds": LADDER_BATCH_PAUSE_SECONDS,
        "batch_max_retries": LADDER_BATCH_MAX_RETRIES,
    }
    if verification_error:
        data["verification_error"] = verification_error
        data["verification_delayed"] = True
    if accepted_actions > 0 and (verified or verification_error or accepted_actions == len(children)):
        return make_success("ladder", name, account, ladder=result, data=data)
    if accepted_actions > 0:
        return make_success("ladder", name, account, ladder=result, data=data)
    fail_text = first_error or (json.dumps(last_payload, sort_keys=True)[:500] if last_payload is not None else "ladder failed")
    return make_failure("ladder", name, account, "LADDER_FAILED", _redact(str(fail_text), credentials), ladder=result)


def _cancel_order_group(credentials: Mapping[str, str], account: str, request: Mapping[str, Any]) -> CanonicalResponse:
    row = _find_market(credentials, request.get("symbol"))
    symbol = str(row.get("symbol") or "").strip()
    side = str(request.get("side") or "").strip().lower()
    if side in {"long"}:
        side = "buy"
    if side in {"short"}:
        side = "sell"
    if side not in {"buy", "sell"}:
        return make_failure("cancel_order_group", name, account, "INVALID_SIDE", "Side must be buy or sell.")
    try:
        before = _live_account(credentials)
    except Exception as exc:  # noqa: BLE001
        if _is_rate_limit_error(exc):
            result = CanonicalCancelGroupResult(
                symbol=_display_symbol(symbol),
                side=side,
                targeted_order_count=0,
                cancelled_order_count=0,
                confirmed_absent_count=0,
                remaining_target_count=0,
                verified=False,
                partial=False,
                status="rate_limited",
                batch_count=0,
                requested_cancel_count=0,
                verified_cancel_count=0,
                rate_limited=True,
                exchange_reason="Bulk rate-limited the open-order read before cancel; wait briefly and try again.",
            )
            return make_failure(
                "cancel_order_group",
                name,
                account,
                "BULK_RATE_LIMITED",
                "Bulk rate-limited the open-order read before cancel; wait briefly and try again.",
                cancel_group=result,
            )
        raise
    targets = _orders_for(before, symbol, side)
    target_ids = [str(r.get("orderId") or r.get("oid") or "") for r in targets if r.get("orderId") or r.get("oid")]
    if not target_ids:
        result = CanonicalCancelGroupResult(_display_symbol(symbol), side, 0, 0, 0, 0, True, False, "success", 0)
        return make_success("cancel_order_group", name, account, cancel_group=result)

    actions = [{"cx": {"c": symbol, "oid": oid}} for oid in target_ids]
    action_batches = _chunk_list(actions, CANCEL_BATCH_SIZE)
    id_batches = _chunk_list(target_ids, CANCEL_BATCH_SIZE)
    batches: list[Dict[str, Any]] = []
    accepted_ids: list[str] = []
    first_error: Optional[str] = None
    rate_limited = False
    last_payload: Any = None

    for batch_index, (batch_actions, batch_ids) in enumerate(zip(action_batches, id_batches)):
        batch_meta: Dict[str, Any] = {
            "index": batch_index,
            "requested": len(batch_actions),
            "ok": False,
            "accepted": 0,
        }
        try:
            payload = _submit_order_with_retries(
                credentials,
                batch_actions,
                max_retries=CANCEL_BATCH_MAX_RETRIES,
                base_sleep=CANCEL_BATCH_RETRY_BASE_SECONDS,
                label="cancel",
                batch_index=batch_index,
            )
            last_payload = payload
            ok = _payload_ok(payload) or "cancelled" in json.dumps(payload, sort_keys=True).lower()
            batch_meta["ok"] = ok
            batch_meta["bulk_status"] = _extract_status(payload) if isinstance(payload, Mapping) else None
            if ok:
                accepted_ids.extend(batch_ids)
                batch_meta["accepted"] = len(batch_ids)
            else:
                text = json.dumps(payload, sort_keys=True)[:300]
                batch_meta["error"] = _redact(text, credentials)
                if first_error is None:
                    first_error = batch_meta["error"]
        except Exception as exc:  # noqa: BLE001
            err = sanitize_error_message(str(exc))
            batch_meta["error"] = _redact(err, credentials)
            if _is_rate_limit_error(exc):
                rate_limited = True
                batch_meta["rate_limited"] = True
                if first_error is None:
                    first_error = (
                        f"Bulk rate-limited cancel batch {batch_index + 1}/{len(action_batches)} "
                        f"after {CANCEL_BATCH_MAX_RETRIES} retries; "
                        f"{len(accepted_ids)}/{len(target_ids)} cancels already accepted."
                    )
                batches.append(batch_meta)
                logger.warning(
                    "Bulk cancel stopped after rate-limit on batch %s/%s (accepted=%s/%s)",
                    batch_index + 1,
                    len(action_batches),
                    len(accepted_ids),
                    len(target_ids),
                )
                break
            if first_error is None:
                first_error = batch_meta["error"]
            batches.append(batch_meta)
            break
        batches.append(batch_meta)
        if not batch_meta["ok"]:
            break
        if batch_index + 1 < len(action_batches):
            time.sleep(CANCEL_BATCH_PAUSE_SECONDS)

    if not accepted_ids and rate_limited:
        result = CanonicalCancelGroupResult(
            symbol=_display_symbol(symbol),
            side=side,
            targeted_order_count=len(target_ids),
            cancelled_order_count=0,
            confirmed_absent_count=0,
            remaining_target_count=len(target_ids),
            verified=False,
            partial=False,
            status="rate_limited",
            batch_count=len(batches),
            batches=batches,
            requested_cancel_count=len(target_ids),
            verified_cancel_count=0,
            rate_limited=True,
            exchange_reason=first_error,
        )
        return make_failure(
            "cancel_order_group",
            name,
            account,
            "BULK_RATE_LIMITED",
            first_error or "Bulk rate-limited the cancel batch transaction; wait briefly and try again.",
            cancel_group=result,
        )

    verification_error = None
    confirmed = 0
    remaining = len(target_ids)
    if accepted_ids:
        time.sleep(1.0)
        try:
            after = _live_account(credentials)
            remaining_ids = {
                str(r.get("orderId") or r.get("oid") or "")
                for r in _orders_for(after, symbol, side)
            }
            confirmed = sum(1 for oid in target_ids if oid not in remaining_ids)
            remaining = len(target_ids) - confirmed
        except Exception as exc:  # noqa: BLE001
            verification_error = sanitize_error_message(str(exc))
            # Treat accepted submit batches as cancelled when verify is rate-limited.
            confirmed = len(accepted_ids)
            remaining = len(target_ids) - confirmed

    verified = remaining == 0 and not verification_error and len(accepted_ids) >= len(target_ids)
    partial = (not verified) and (confirmed > 0 or len(accepted_ids) > 0)
    if verified:
        status = "success"
    elif rate_limited and confirmed == 0 and not accepted_ids:
        status = "rate_limited"
    elif verification_error and accepted_ids:
        status = "submitted"
    elif partial:
        status = "partial"
    else:
        status = "failed"

    result = CanonicalCancelGroupResult(
        symbol=_display_symbol(symbol),
        side=side,
        targeted_order_count=len(target_ids),
        cancelled_order_count=confirmed,
        confirmed_absent_count=confirmed if not verification_error else 0,
        remaining_target_count=remaining,
        verified=verified,
        partial=partial,
        status=status,
        batch_count=len(batches),
        batches=batches,
        requested_cancel_count=len(target_ids),
        verified_cancel_count=confirmed if not verification_error else None,
        rate_limited=True if rate_limited else (_is_rate_limit_error(RuntimeError(verification_error)) if verification_error else None),
        exchange_reason=first_error or verification_error,
    )
    data: Dict[str, Any] = {
        "requested": len(target_ids),
        "succeeded": confirmed,
        "failed": remaining,
        "batch_size": CANCEL_BATCH_SIZE,
        "batch_count": len(batches),
        "batch_plan": [{"index": i, "size": len(b)} for i, b in enumerate(action_batches)],
        "batches": batches,
        "accepted_submit_count": len(accepted_ids),
    }
    if verification_error:
        data["verification_error"] = verification_error
        data["verification_delayed"] = True
    if last_payload is not None and isinstance(last_payload, Mapping):
        data["bulk_status"] = _extract_status(last_payload)
    if verified or (accepted_ids and (verification_error or confirmed > 0)):
        return make_success("cancel_order_group", name, account, cancel_group=result, data=data)
    fail_text = first_error or (
        json.dumps(last_payload, sort_keys=True)[:500] if last_payload is not None else "cancel failed"
    )
    return make_failure(
        "cancel_order_group",
        name,
        account,
        "CANCEL_FAILED",
        _redact(str(fail_text), credentials),
        cancel_group=result,
    )

def _balance(credentials: Mapping[str, str], account: str) -> CanonicalResponse:
    payload = _account_query(credentials, "fullAccount")
    full_account = _extract_full_account(payload)
    if not full_account:
        return make_failure(
            operation="balance",
            exchange=name,
            account=account,
            code="ACCOUNT_NOT_FOUND",
            message="Bulk account snapshot was empty.",
        )
    summary = _portfolio_from_account(full_account)
    return make_success(
        operation="balance",
        exchange=name,
        account=account,
        balance=CanonicalBalance(value=summary.account_value, unit=summary.unit),
        portfolio_summary=summary,
        data={
            "account_pubkey": str(credentials.get("account_pubkey") or ""),
            "kind": full_account.get("kind"),
            "position_count": len(full_account.get("positions") or []),
            "open_order_count": _open_order_count(full_account),
        },
    )


def _positions_orders(
    credentials: Mapping[str, str],
    account: str,
    *,
    operation: str = "positions_orders",
) -> CanonicalResponse:
    payload = _account_query(credentials, "fullAccount")
    full_account = _extract_full_account(payload)
    if not full_account:
        return make_failure(
            operation=operation,
            exchange=name,
            account=account,
            code="ACCOUNT_NOT_FOUND",
            message="Bulk account snapshot was empty.",
        )
    # Conditional orders live on Bulk's separate trigger book, which the
    # dedicated openOrders query exposes. Merge them into the snapshot so
    # the position rows can carry their live TP and SL.
    try:
        conditional_rows = _conditional_orders(credentials)
    except Exception:  # noqa: BLE001 - the snapshot alone is still usable
        conditional_rows = []
    if conditional_rows:
        merged = dict(full_account)
        existing = list(full_account.get("openOrders") or [])
        seen = {str(r.get("orderId") or r.get("oid") or "") for r in existing}
        for row in conditional_rows:
            oid = str(row.get("orderId") or row.get("oid") or "")
            if oid and oid in seen:
                continue
            # Only conditional rows belong on the trigger book; anything else
            # is already represented in the account snapshot.
            if _classification(str(row.get("orderType") or ""), bool(row.get("reduceOnly"))) \
                    not in {"take_profit", "stop_loss", "range"}:
                continue
            existing.append(row)
        merged["openOrders"] = existing
        full_account = merged
    summary = _portfolio_from_account(full_account)
    positions = _positions_from_account(full_account)
    # Wizard Positions Management only needs the position rows; still include
    # order metadata so Positions & Orders stays complete on the same path.
    return make_success(
        operation=operation,
        exchange=name,
        account=account,
        portfolio_summary=summary,
        positions=positions,
        open_order_count=_open_order_count(full_account),
        order_groups=_order_groups_from_account(full_account),
        data={
            "account_pubkey": str(credentials.get("account_pubkey") or ""),
            "kind": full_account.get("kind"),
            "position_count": len(positions),
        },
    )



_close_guard_lock = threading.Lock()
_close_guard: set[tuple[str, str, bool]] = set()


def _position_rows(full_account: Mapping[str, Any], symbol: str) -> list[Dict[str, Any]]:
    rows = full_account.get("positions")
    if not isinstance(rows, list):
        raise ValueError("Bulk fullAccount positions must be an array")
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("Bulk fullAccount contains a malformed position row")
    return [
        row for row in rows
        if str(row.get("symbol") or "").strip().upper() == symbol.upper()
        and _decimal(row.get("size")) != 0
    ]


def _validate_close_snapshot(credentials: Mapping[str, str], account: str, snapshot: Any) -> Mapping[str, Any]:
    """Validate the account-bound fullAccount snapshot used by close verification."""
    expected_alias = str(credentials.get("account") or "").strip().casefold()
    if expected_alias and expected_alias != str(account or "").strip().casefold():
        raise ValueError("Bulk credentials do not match the requested account alias")
    account_pubkey = str(credentials.get("account_pubkey") or "").strip()
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", account_pubkey):
        raise ValueError("Bulk query account identity is missing or malformed")
    if not isinstance(snapshot, Mapping):
        raise ValueError("Bulk fullAccount response is not an object")
    for identity_key in ("user", "account", "account_pubkey", "pubkey"):
        echoed_identity = snapshot.get(identity_key)
        if echoed_identity is not None and str(echoed_identity).strip() != account_pubkey:
            raise PermissionError("Bulk fullAccount identity does not match the requested account")
    positions = snapshot.get("positions")
    if not isinstance(positions, list):
        raise ValueError("Bulk fullAccount response omitted its positions array")
    for row in positions:
        if not isinstance(row, Mapping) or not str(row.get("symbol") or "").strip():
            raise ValueError("Bulk fullAccount contains a malformed position row")
        try:
            position_size = Decimal(str(row.get("size")))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError("Bulk fullAccount contains an invalid position size") from exc
        if not position_size.is_finite():
            raise ValueError("Bulk fullAccount contains a non-finite position size")
    return snapshot


def _position_action_status(payload: Any) -> Dict[str, Any]:
    """Parse Bulk's tagged order statuses without treating transaction acceptance as a fill."""
    status_classes = {
        "filled": "filled",
        "partiallyFilled": "partially_filled",
        "working": "pending",
        "resting": "pending",
        "triggered": "pending",
        "cancelledIoc": "cancelled",
        "cancelledRiskLimit": "cancelled",
        "cancelledSelfCrossing": "cancelled",
        "cancelledReduceOnly": "cancelled",
        "cancelled": "cancelled",
        "siblingCancelled": "cancelled",
        "triggerFailed": "cancelled",
        "rejectedCrossing": "rejected",
        "rejectedDuplicate": "rejected",
        "rejectedRiskLimit": "rejected",
        "rejectedInvalid": "rejected",
        "cancelOneRejected": "rejected",
        "cancelAllRejected": "rejected",
        "error": "rejected",
        # Recognize the remaining documented transaction status tags, but
        # never interpret non-order actions as a close fill or rejection.
        "deposit": "unknown",
        "depositFailed": "unknown",
        "agentWallet": "unknown",
        "agentWalletFailed": "unknown",
        "transfer": "unknown",
        "transferFailed": "unknown",
        "createSubAccount": "unknown",
        "createSubAccountFailed": "unknown",
        "removeSubAccount": "unknown",
        "removeSubAccountFailed": "unknown",
        "renameSubAccount": "unknown",
        "renameSubAccountFailed": "unknown",
    }
    statuses: list[str] = []
    ids: list[str] = [str(x) for x in _bulk_order_ids_from_payload(payload)]
    reasons: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            for key in value:
                if key in status_classes:
                    statuses.append(key)
            for child in value.values():
                if isinstance(child, (Mapping, list)):
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(payload)

    # Collect the exchange's own rejection reasons. Bulk reports them in two
    # shapes:
    #   * order-level: {"rejectedInvalid": {"oid": "...", "reason": "..."}}
    #   * transaction-level: {"error": {"message": "..."}}
    def collect_reasons(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, inner in value.items():
                if isinstance(inner, Mapping):
                    for reason_key in ("reason", "message"):
                        reason = inner.get(reason_key)
                        if reason:
                            text = str(reason).strip()
                            if text:
                                reasons.append(text)
                elif isinstance(inner, list):
                    collect_reasons(inner)
                elif key in {"reason", "message"} and isinstance(inner, str):
                    text = inner.strip()
                    if text:
                        reasons.append(text)
                collect_reasons(inner)
        elif isinstance(value, list):
            for inner in value:
                collect_reasons(inner)

    collect_reasons(payload)

    unique = list(dict.fromkeys(statuses))
    # The legacy rule ("exactly one tag, otherwise unknown") turned a FILLED
    # market IOC - reported as BOTH "working" and "filled" - into "unknown",
    # which made the agent report a successful close as
    # CLOSE_OUTCOME_UNKNOWN (production, 2026-11-29).
    #
    # The classification is now RANK-BASED and evidence-aware: the tags are
    # ranked by how terminal they are, and the execution evidence decides
    # whether a cancellation erased a confirmed fill.
    execution = _classify_execution(payload)
    outcome = execution["outcome"]
    legacy = {
        "filled": "filled",
        "partially_filled": "partially_filled",
        "partially_filled_cancelled": "partially_filled",
        "filled_cancelled": "filled",
        "pending": "pending",
        "cancelled": "cancelled",
        "rejected": "rejected",
        "unknown": "unknown",
    }
    classification = legacy.get(outcome, "unknown")
    return {
        "classification": classification,
        "outcome": outcome,
        "statuses": unique,
        "order_ids": ids,
        "reasons": list(dict.fromkeys(reasons)),
        "filled_sz": execution["filled_sz"],
        "total_sz": execution["total_sz"],
        "avg_px": execution["avg_px"],
        "execution": execution["execution"],
    }


def _lane_position_size(rows: list[Dict[str, Any]], isolated: bool) -> Decimal:
    lane_rows = [row for row in rows if row.get("iso") is isolated]
    if len(lane_rows) > 1:
        raise ValueError("Multiple Bulk position rows match the target market and lane")
    return _decimal(lane_rows[0].get("size")) if lane_rows else Decimal("0")


def _conditional_rows(full_account: Mapping[str, Any], symbol: str) -> list[Dict[str, Any]]:
    """Return the live conditional (TP/SL) rows for one native symbol.

    Bulk keeps conditional orders on a separate trigger book, but they are
    still reported in ``openOrders`` with an ``orderType`` of ``stop`` or
    ``takeProfit`` and a populated ``trigger`` block.
    """
    raw_rows = full_account.get("openOrders")
    rows: Iterable[Any] = raw_rows if isinstance(raw_rows, list) else []
    out: list[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("symbol") or "").strip().upper() != symbol.upper():
            continue
        if _classification(str(row.get("orderType") or ""), bool(row.get("reduceOnly"))) not in {"take_profit", "stop_loss", "range"}:
            continue
        out.append(row)
    return out


def _protection_rows(
    credentials: Mapping[str, str], symbol: str,
    fallback_snapshot: Optional[Mapping[str, Any]] = None,
) -> dict[str, list[Dict[str, Any]]]:
    """Bucket the account's live TP and SL conditionals for one symbol.

    The dedicated ``openOrders`` query is the AUTHORITATIVE view of the
    conditional trigger book - the account snapshot does not always carry the
    conditionals (the take-profit was missing from ``fullAccount`` while the
    trigger book had it, on 2026-11-29), so it is read first.

    When the trigger book is unavailable the caller's own snapshot is used.
    A FRESH read is never issued here: an extra read would race the close
    and would consume a read the close path needs.
    """
    rows: list[Dict[str, Any]] = []
    try:
        rows = _conditional_orders(credentials)
    except Exception:  # noqa: BLE001 - fall back to the snapshot below
        rows = []
    if not rows and isinstance(fallback_snapshot, Mapping):
        try:
            rows = _conditional_rows(fallback_snapshot, symbol)
        except Exception:  # noqa: BLE001
            rows = []
    return _bucket_protection_rows(rows, symbol)


def _bucket_protection_rows(
    rows: Iterable[Any], symbol: str
) -> dict[str, list[Dict[str, Any]]]:
    """Split conditional rows into take-profit and stop-loss buckets.

    A row is bucketed by its ACTION KIND (``takeProfit`` / ``stop``), not by
    its trigger direction and not by the sign of its resting size:

    * the action kind is what the exchange set the order up as;
    * the trigger direction says WHICH side of the mark the order waits on
      and, together with the kind, which position it protects;
    * the resting size sign reflects the trigger leg, not the position
      side, so it must not be used to tell a take profit from a stop loss.

    A row whose kind is unknown is not bucketed: guessing would let the
    agent cancel the wrong protection.
    """
    buckets: dict[str, list[Dict[str, Any]]] = {"tp": [], "sl": []}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("symbol") or "").strip().upper() != symbol.upper():
            continue
        classification = _classification(
            str(row.get("orderType") or ""), bool(row.get("reduceOnly"))
        )
        if classification == "range":
            # A native range order carries BOTH legs in ONE order. It is
            # expanded into its two legs so the caller sees a take profit
            # and a stop loss; both legs keep the range order's own id.
            for leg in _range_order_legs(row):
                buckets[str(leg.get("leg_bucket") or "sl")].append(leg)
            continue
        if classification not in {"take_profit", "stop_loss"}:
            continue
        buckets["tp" if classification == "take_profit" else "sl"].append(row)
    return buckets


def _conditional_trigger_price(row: Mapping[str, Any]) -> Optional[Decimal]:
    """Read a conditional's trigger price (the ``trigger.px`` block first)."""
    trigger = row.get("trigger")
    if isinstance(trigger, Mapping):
        raw = trigger.get("px")
        if raw is not None:
            return _decimal(raw)
    for key in ("triggerPrice", "price"):
        raw = row.get(key)
        if raw is not None:
            return _decimal(raw)
    return None


def _protection_trigger_direction(kind: str, position_side: str) -> bool:
    """The trigger direction (``d``) of a protective conditional.

    ``d`` is the TRIGGER DIRECTION on the wire, not the closing side:
    ``true`` fires at/above the threshold, ``false`` fires at/below it.
    Bulk's own docs and a live testnet check agree:

        take profit : fires ABOVE for a long, BELOW for a short
        stop loss   : fires BELOW for a long, ABOVE for a short

    The official bulk-keychain SDK calls the same field ``is_buy``, which is
    misleading for ``st``/``tp``: for those actions the exchange reads it as
    the trigger direction. The executed order is always a reduce-only close,
    so the side that actually closes the position is a separate calculation
    (see :func:`_protection_closing_side`).
    """
    if kind == "tp":
        return position_side == "long"
    if kind == "st":
        return position_side == "short"
    raise ValueError(f"Unsupported Bulk protection kind: {kind!r}")


def _protection_closing_side(position_side: str) -> str:
    """The order side that closes a position.

    A long is closed by selling, a short by buying. This is deliberately
    kept apart from the trigger direction: the two answer different
    questions, and conflating them is what produced inverted take-profits.
    """
    return "sell" if position_side == "long" else "buy"


def _range_order_legs(
    row: Mapping[str, Any],
    position_side: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Split a native RANGE / OCO order into its two protection legs.

    A Bulk range order is ONE native order that carries BOTH protection
    legs: a stop loss at the lower trigger and a take profit at the upper
    trigger, linked so that firing one cancels the other. The two legs SHARE
    the range order's own order id - there is no separate id per leg - so
    every leg keeps ``oid`` pointing at the range order and also records the
    range order's id in ``range_oid``.

    The leg a trigger represents depends on the POSITION direction:

        long  -> the UPPER trigger is the take profit, the LOWER the stop
        short -> the LOWER trigger is the take profit, the UPPER the stop

    That is the mirror of the standalone ``tp`` / ``st`` rule, and it is the
    opposite of the standalone conditional convention (where a take profit
    above the mark protects a long). The range order is a COLLAR around the
    position, so both legs sit on the far side of the entry, and it is the
    position direction that says which leg is which.

    The trigger levels are read from the order's ``trigger`` block when it
    carries both ends, and otherwise from the order's own price fields. A
    range order whose levels cannot both be read yields NO legs: guessing
    would let the agent cancel the wrong protection.
    """
    if _classification(str(row.get("orderType") or ""),
                       bool(row.get("reduceOnly"))) != "range":
        return []
    trigger = row.get("trigger")
    if not isinstance(trigger, Mapping):
        trigger = {}

    def _level(*names: str) -> Optional[Decimal]:
        for name in names:
            for source in (trigger, row):
                if not isinstance(source, Mapping):
                    continue
                raw = source.get(name)
                if raw is None:
                    continue
                value = _decimal(raw)
                if value > 0:
                    return value
        return None

    # The live range order reports its two levels as ``trigger.px`` (the
    # lower one) and ``trigger.pxHi`` (the upper one), with ``trigger.oco``
    # naming the linked order. The order's own price fields are the
    # fallback for a different shape.
    lower = _level("pmin", "px", "lowerPrice", "stopPrice", "pxMin")
    upper = _level("pmax", "pxHi", "upperPrice", "takeProfitPrice", "pxMax")
    if lower is None or upper is None:
        return []
    if lower > upper:
        lower, upper = upper, lower
    if lower == upper:
        return []

    # The position direction decides which leg is which. Without it the
    # order cannot be mapped onto a take profit and a stop loss at all.
    side = position_side
    if side is None:
        side = _range_order_position_side(row)
    if side not in ("long", "short"):
        return []

    lower_is_tp = side == "short"
    legs: List[Dict[str, Any]] = []
    for price, is_tp in ((lower, lower_is_tp), (upper, not lower_is_tp)):
        leg = dict(row)
        leg["orderType"] = "takeProfit" if is_tp else "stop"
        leg["trigger"] = {"isAbove": price == upper, "px": float(price)}
        leg["leg_price"] = float(price)
        leg["leg_bucket"] = "tp" if is_tp else "sl"
        # Both legs SHARE the range order's own order id: there is no
        # separate id per leg, so cancelling either leg cancels the range
        # order and therefore BOTH legs.
        range_oid = str(row.get("orderId") or row.get("oid") or "").strip()
        leg["orderId"] = range_oid
        leg["oid"] = range_oid
        leg["range_oid"] = range_oid
        leg["is_range_leg"] = True
        legs.append(leg)
    return legs


def _range_order_position_side(row: Mapping[str, Any]) -> Optional[str]:
    """Which position side a native range order collars.

    A range order is a collar AROUND a position, so the position direction
    is what tells the two legs apart. The exchange reports it through the
    order's own direction field; when that is absent the size sign is used,
    because a range order's size sign DOES follow the position (unlike a
    standalone conditional, whose size sign follows the trigger leg).
    """
    for name in ("d", "isBuy", "is_buy", "positionIsBuy"):
        raw = row.get(name)
        if isinstance(raw, bool):
            return "long" if raw else "short"
    side = row.get("positionSide") or row.get("side")
    if isinstance(side, str) and side.strip().lower() in ("long", "short"):
        return side.strip().lower()
    raw_size = row.get("size")
    if raw_size is not None:
        value = _decimal(raw_size)
        if value != 0:
            return "long" if value > 0 else "short"
    return None


def _conditional_protected_side(row: Mapping[str, Any]) -> Optional[str]:
    """Which position side a live conditional protects.

    Derived from the action kind together with the trigger direction, which
    is what the exchange itself pairs them with:

        take profit above -> protects a long    (take profit below -> short)
        stop        below -> protects a long    (stop        above -> short)

    Returns ``None`` when the row is not a conditional or does not carry a
    usable trigger direction.
    """
    classification = _classification(
        str(row.get("orderType") or ""), bool(row.get("reduceOnly"))
    )
    if classification not in {"take_profit", "stop_loss"}:
        return None
    is_above = _conditional_is_above(row)
    if is_above is None:
        return None
    if classification == "take_profit":
        return "long" if is_above else "short"
    return "short" if is_above else "long"


def _conditional_is_above(row: Mapping[str, Any]) -> Optional[bool]:
    """Read a conditional's trigger direction (``trigger.isAbove``)."""
    trigger = row.get("trigger")
    if isinstance(trigger, Mapping) and trigger.get("isAbove") is not None:
        return bool(trigger.get("isAbove"))
    return None


def _protection_rows_for_position(
    credentials: Mapping[str, str],
    full_account: Mapping[str, Any],
    symbol: str,
    isolated: bool,
    position_side: Optional[str] = None,
    snapshot_only: bool = False,
) -> dict[str, list[Dict[str, Any]]]:
    """Bucket the live TP/SL conditionals that protect one position lane.

    The order side is not used to select the rows: on the trigger book the
    stored size sign reflects the trigger leg, while the exchange executes a
    fired conditional as a reduce-only close against the position, so every
    conditional resting here protects the position.

    The lane is what separates them: a base-account position is not protected
    by a conditional that lives in an isolated account, and vice versa.

    The PROTECTED SIDE is what separates a take profit from a stop loss for
    a given position. A long is protected by a take profit above the mark
    and a stop loss below it; a short is the mirror. A conditional whose
    trigger direction does not match the position is therefore NOT a
    protection for it and is excluded - otherwise the agent could report a
    take profit for a short position that is really a stop loss.

    ``snapshot_only`` restricts the read to the account snapshot that was
    already fetched. The post-close path uses it so that tidying up the
    protection never issues an extra network query that could race the close.
    """
    buckets: dict[str, list[Dict[str, Any]]] = {"tp": [], "sl": []}
    if snapshot_only:
        source = _conditional_rows(full_account, symbol)
    else:
        source = []
        for bucket, rows in _protection_rows(
                credentials, symbol, fallback_snapshot=full_account).items():
            source.extend(rows)

    # A native range order is ONE order with BOTH legs. It is expanded here
    # so the rest of the agent sees a take profit and a stop loss that
    # happen to share one order id - and so a range order placed by the
    # Bulk web client is recognised exactly like one this agent placed.
    expanded: list[Dict[str, Any]] = []
    for row_item in source:
        if _classification(str(row_item.get("orderType") or ""),
                           bool(row_item.get("reduceOnly"))) == "range":
            expanded.extend(_range_order_legs(row_item, position_side))
        else:
            expanded.append(row_item)

    for row_item in expanded:
        size = _decimal(row_item.get("size") if row_item.get("size") is not None else row_item.get("originalSize"))
        if size == 0:
            continue
        row_iso = row_item.get("iso")
        if isinstance(row_iso, bool) and row_iso != isolated:
            continue
        protected_side = _conditional_protected_side(row_item)
        if (
            position_side
            and protected_side is not None
            and protected_side != position_side
        ):
            # Protects the opposite side of the market - not ours.
            continue
        bucket = "tp" if _classification(
            str(row_item.get("orderType") or ""), bool(row_item.get("reduceOnly"))) == "take_profit" else "sl"
        buckets[bucket].append(row_item)
    return buckets


def _write_range_action(discriminant: int, row: Mapping[str, Any],
                        arity: Mapping[str, int]) -> bytes:
    """Encode a native RANGE / OCO action (``rng``=7) for one layout.

    Canonical wincode, matching the official bulk-keychain SDK's
    ``TxRangeOco`` serialisation exactly (byte-equivalence proven against
    the official WASM signer for long, short, optional limit prices, the
    isolated lane and a mixed batch):

        disc u32 LE | symbol (u64 len + utf8) | d u8 | size u64 scaled
        | pmin u64 scaled | pmax u64 scaled
        | lmin Option<scaled> | lmax Option<scaled> | iso u8
        | [commission Option]        when arity >= 9
        | [sl_slippage Option]      when arity == 11
        | [tp_slippage Option]      when arity == 11

    ``d`` is the POSITION DIRECTION, NOT the trigger direction. That is the
    one place where ``rng`` differs from ``tp``/``st``: for those, ``d``
    selects WHICH SIDE of the mark the trigger waits on; for a range order
    the order is a COLLAR around the position, so ``d`` says whether the
    position is long or short. Proven by the official WASM oracle: the long
    collar matches with ``d = true`` and the short collar with ``d =
    false``, and the cross-combinations match nothing.

    ``pmin`` is the LOWER collar level (the stop leg for a long, the take
    profit leg for a short) and ``pmax`` is the UPPER one. ``lmin`` and
    ``lmax`` are the OPTIONAL limit prices for the two legs: when they are
    absent the leg fills as a market order.

    The size is sent as an absolute quantity: the wire field is an
    unsigned fixed-point number, so the direction is expressed by ``d`` and
    by the reduce-only routing, not by a sign on the size.
    """
    symbol = str(row.get("c") or "").strip()
    if not symbol:
        raise ValueError("Bulk range action requires a symbol")
    pmin = _decimal(row.get("pmin"))
    pmax = _decimal(row.get("pmax"))
    if pmin <= 0 or pmax <= 0:
        raise ValueError("Bulk range action requires positive pmin and pmax")
    if pmin > pmax:
        pmin, pmax = pmax, pmin
    lmin = row.get("lmin")
    lmax = row.get("lmax")
    body = [
        struct.pack("<I", discriminant),
        _write_string(symbol),
        _write_bool(bool(row.get("d"))),
        _write_scaled(row.get("sz")),
        _write_scaled(pmin),
        _write_scaled(pmax),
        b"\x00" if lmin is None else b"\x01" + _write_scaled(lmin),
        b"\x00" if lmax is None else b"\x01" + _write_scaled(lmax),
        _write_bool(bool(row.get("i", False))),
    ]
    range_arity = int(arity.get("range", 11))
    if range_arity >= 9:
        body.append(_write_option_commission(row))
    if range_arity == 11:
        sl_slippage = row.get("slSlippage")
        tp_slippage = row.get("tpSlippage")
        body.append(b"\x00" if sl_slippage is None else b"\x01" + _write_scaled(sl_slippage))
        body.append(b"\x00" if tp_slippage is None else b"\x01" + _write_scaled(tp_slippage))
    return b"".join(body)


def _bulk_range_action(
    *,
    symbol: str,
    size: Decimal,
    pmin: Decimal,
    pmax: Decimal,
    is_long: bool,
    isolated: bool,
    lmin: Optional[Decimal] = None,
    lmax: Optional[Decimal] = None,
) -> Dict[str, Any]:
    """Build a native Bulk RANGE / OCO action (``rng``).

    A range order is ONE order carrying BOTH protection legs: a stop loss
    at the lower collar level and a take profit at the upper one, linked so
    that firing either cancels the other.

    ``d`` is the POSITION DIRECTION (``true`` = long collar), NOT the
    trigger direction: for a range order the order is a collar AROUND the
    position, so ``d`` says whether the position is long or short. This is
    the one place where ``rng`` differs from ``tp``/``st``, where ``d``
    selects the trigger direction. Proven byte-exact against the official
    WASM signer for both directions.

    ``pmin`` is the LOWER level and ``pmax`` the UPPER one, always in that
    order on the wire regardless of which leg they represent: for a long
    the lower level is the stop loss and the upper is the take profit; for
    a short it is the mirror.

    ``lmin`` / ``lmax`` are the OPTIONAL limit prices for the two legs. When
    they are absent the leg fills as a market order on trigger.

    The size is sent as an absolute quantity: the wire field is an
    unsigned fixed-point number, so the direction is expressed by ``d`` and
    by the reduce-only routing, never by a sign.
    """
    lower = min(pmin, pmax)
    upper = max(pmin, pmax)
    row = {
        "c": symbol,
        "d": bool(is_long),
        "sz": float(abs(size)),
        "pmin": float(lower),
        "pmax": float(upper),
        "lmin": None if lmin is None else float(lmin),
        "lmax": None if lmax is None else float(lmax),
        "i": bool(isolated),
    }
    return {"rng": row}


def _reconcile_protection_order(
    credentials: Mapping[str, str],
    symbol: str,
    oid: str,
) -> Optional[bool]:
    """Is the order still resting, according to the AUTHORITATIVE book?

    Used after an ambiguous cancellation or an ambiguous replacement: the
    trigger book is the authority, so the agent never acts on a stale
    belief about whether an order exists. Returns ``True`` when the order
    is still resting, ``False`` when it is gone, and ``None`` when the
    book could not be read at all - and ``None`` must NOT be treated as
    "absent".
    """
    if not oid:
        return None
    try:
        rows = _conditional_orders(credentials)
    except Exception:  # noqa: BLE001 - an unreadable book is not an absence
        return None
    for row in rows:
        if str(row.get("orderId") or row.get("oid") or "") == oid:
            return True
    return False


def _apply_range_protection(
    credentials: Mapping[str, str],
    account: str,
    operation: str,
    exchange: str,
    symbol: str,
    isolated: bool,
    position_side: str,
    abs_size: Decimal,
    plan: Mapping[str, Any],
    quantized_price: Decimal,
    trigger_above: bool,
    closing_side: str,
    label: str,
    other_label: str,
    is_tp: bool,
    current_side: str,
    current_size_text: str,
    tick: Decimal,
    market: Mapping[str, Any],
) -> CanonicalResponse:
    """Place or replace a native RANGE / OCO protection.

    This is the path for the two OCO cases:

    ``convert``
        the requested leg does not exist but the other leg does as a
        STANDALONE conditional - cancel it and place a native range order
        carrying both legs.

    ``replace_range``
        the requested leg is already part of a native range order - cancel
        that range order and place a new one with the requested leg at the
        new trigger price and the other leg at ITS existing price, type and
        direction.

    Both are a cancel followed by a create. They are kept in SEPARATE
    transactions because a cancel-and-create batch is NOT atomic (measured
    on Bulk testnet, 2026-11-29: a batch that cancelled a conditional and
    then placed a rejected order DID cancel the conditional and DID fail
    the second action). The replacement is submitted only after the
    cancellation is CONFIRMED, so a failed cancellation never leaves the
    position unprotected.

    If the cancellation succeeds and the replacement fails, the ORIGINAL
    protection is restored and the remaining exposure is reported.
    """
    tp_level = _decimal(plan.get("tp_level") or 0)
    sl_level = _decimal(plan.get("sl_level") or 0)
    if tp_level <= 0 or sl_level <= 0:
        return make_failure(
            operation, exchange, account, "PROTECTION_RANGE_LEVELS_UNKNOWN",
            "The two collar levels of the range order could not be "
            "established, so no range order was placed.",
            data={"retry_safe": False},
        )

    # The protected quantity is the SMALLER of the two legs' quantities, so
    # an intentionally partial protection is preserved and neither leg is
    # silently increased.
    covered = _decimal(plan.get("covered_size") or abs_size)
    if covered <= 0:
        covered = abs_size
    discrepancy = plan.get("quantity_discrepancy")
    discrepancy_note = ""
    if discrepancy is not None and _decimal(discrepancy) > 0:
        discrepancy_note = (
            f" The existing protection covered {_plain_decimal(covered)} "
            f"against a {_plain_decimal(abs_size)} position; that quantity "
            f"was preserved exactly, so neither leg was silently increased "
            f"or reduced."
        )

    # ---- cancel what has to go -----------------------------------------
    cancel_oid = ""
    cancel_rows: List[Dict[str, Any]] = []
    if plan_action_is_replace_range(plan):
        target = plan.get("row") or {}
        cancel_oid = str(target.get("orderId") or target.get("oid") or "").strip()
        cancel_rows = [target]
    else:
        other = plan.get("other_row") or {}
        cancel_oid = str(other.get("orderId") or other.get("oid") or "").strip()
        cancel_rows = [other]
    if not cancel_oid:
        return make_failure(
            operation, exchange, account, "PROTECTION_ORDER_ID_MISSING",
            f"The live {label} order has no order id to cancel.",
        )
    try:
        cancel_response = _submit_order(
            credentials, [{"cx": {"c": symbol, "oid": cancel_oid}}])
    except Exception as exc:  # noqa: BLE001
        # The cancellation is AMBIGUOUS: the request may or may not have
        # reached Bulk. The authoritative trigger book is asked before
        # anything else happens - if the order is still resting the
        # replacement must NOT be placed (it would duplicate the
        # protection), and if it is gone the replacement proceeds.
        still_resting = _reconcile_protection_order(
            credentials, symbol, cancel_oid)
        if still_resting is True:
            return make_failure(
                operation, exchange, account, "PROTECTION_REPLACEMENT_UNCERTAIN",
                "The cancellation of the previous protection was not "
                "confirmed, and the order is still resting on the trigger "
                "book, so no replacement was placed and the existing "
                "protection was left in place. No automatic retry was made.",
                data={"retry_safe": False, "order_id": cancel_oid,
                      "error_type": type(exc).__name__,
                      "reconciled": "still_resting"},
            )
        if still_resting is None:
            return make_failure(
                operation, exchange, account, "PROTECTION_REPLACEMENT_UNCERTAIN",
                "The cancellation of the previous protection was not "
                "confirmed and the trigger book could not be read, so it "
                "could not be established whether the protection is still "
                "in place. No replacement was placed and no automatic "
                "retry was made.",
                data={"retry_safe": False, "order_id": cancel_oid,
                      "error_type": type(exc).__name__,
                      "reconciled": "book_unreadable"},
            )
        # The order is confirmed GONE: proceed with the replacement.
        cancel_parsed = {"classification": "cancelled", "order_ids": [],
                         "reasons": []}
    else:
        cancel_parsed = _position_action_status(cancel_response)
    if cancel_parsed["classification"] == "rejected":
        return make_failure(
            operation, exchange, account, "PROTECTION_REPLACEMENT_REJECTED",
            f"Bulk rejected the replacement of the existing {label}."
            + _reason_suffix(cancel_parsed),
            data={"order_ids": cancel_parsed["order_ids"],
                  "bulk_reasons": cancel_parsed["reasons"]},
        )

    # ---- place the new range order -------------------------------------
    action = _bulk_range_action(
        symbol=symbol, size=covered,
        pmin=min(tp_level, sl_level), pmax=max(tp_level, sl_level),
        is_long=(position_side == "long"), isolated=isolated,
    )
    try:
        response = _submit_order(credentials, [action])
    except Exception as exc:  # noqa: BLE001
        # The placement is AMBIGUOUS. The authoritative trigger book is asked
        # whether the range order actually exists BEFORE anything is
        # restored: if it is resting, restoring the original protection
        # would create a DUPLICATE.
        try:
            after_account = _validate_close_snapshot(
                credentials, account, _live_account(credentials))
            after_protection = _protection_rows_for_position(
                credentials, after_account, symbol, isolated, position_side)
            after_tp = list(after_protection.get("tp") or [])
            after_sl = list(after_protection.get("sl") or [])
            exists = bool(after_tp) and bool(after_sl)
        except Exception:  # noqa: BLE001
            after_tp, after_sl, exists = [], [], None
        if exists:
            return make_failure(
                operation, exchange, account, "PROTECTION_SUBMISSION_UNCERTAIN",
                "Bulk did not confirm the range order, but the trigger book "
                "shows it IS in place, so nothing was restored and no "
                "duplicate protection was created. No automatic retry was "
                "made.",
                data={"retry_safe": False, "error_type": type(exc).__name__,
                      "reconciled": "range_exists",
                      "position_unprotected": False},
            )
        if exists is None:
            return make_failure(
                operation, exchange, account, "PROTECTION_SUBMISSION_UNCERTAIN",
                "Bulk did not confirm the range order and the trigger book "
                "could not be read, so it could not be established whether "
                "the protection exists. Nothing was restored and no "
                "automatic retry was made.",
                data={"retry_safe": False, "error_type": type(exc).__name__,
                      "reconciled": "book_unreadable"},
            )
        # The range order is confirmed ABSENT: the original protection can
        # be restored safely.
        restored = _restore_range_protection(
            credentials, cancel_rows, symbol, isolated, position_side)
        return make_failure(
            operation, exchange, account, "PROTECTION_SUBMISSION_UNCERTAIN",
            "Bulk did not confirm the range order. No automatic retry was "
            "made."
            + _unprotected_note(restored, bool(cancel_rows), label),
            data={"retry_safe": False, "error_type": type(exc).__name__,
                  "reconciled": "range_absent",
                  "previous_protection_restored": restored,
                  "position_unprotected": bool(cancel_rows) and restored is False},
        )
    parsed = _position_action_status(response)
    if parsed["classification"] == "rejected":
        restored = _restore_range_protection(
            credentials, cancel_rows, symbol, isolated, position_side)
        return make_failure(
            operation, exchange, account, "PROTECTION_REJECTED",
            "Bulk rejected the range order."
            + _reason_suffix(parsed)
            + _unprotected_note(restored, bool(cancel_rows), label),
            data={"order_ids": parsed["order_ids"], "retry_safe": False,
                  "previous_protection_restored": restored,
                  "position_unprotected": bool(cancel_rows) and restored is False,
                  "bulk_reasons": parsed["reasons"],
                  "native_statuses": parsed["statuses"]},
        )

    # ---- verify through the authoritative openOrders -------------------
    try:
        after_account = _validate_close_snapshot(
            credentials, account, _live_account(credentials))
        after_protection = _protection_rows_for_position(
            credentials, after_account, symbol, isolated, position_side)
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation, exchange, account, "PROTECTION_VERIFICATION_UNAVAILABLE",
            "Bulk returned a response but a valid, account-bound snapshot "
            "could not verify the range order; no retry was made.",
            data={"retry_safe": False, "order_ids": parsed["order_ids"],
                  "verification_error": sanitize_error_message(str(exc))},
        )
    after_tp = list(after_protection.get("tp") or [])
    after_sl = list(after_protection.get("sl") or [])
    if len(after_tp) != 1 or len(after_sl) != 1:
        return make_failure(
            operation, exchange, account, "PROTECTION_NOT_VERIFIED",
            f"Expected exactly one take profit and one stop loss after the "
            f"range order but found {len(after_tp)} and {len(after_sl)}."
            + (" The position is currently UNPROTECTED."
               if not after_tp or not after_sl else ""),
            data={"retry_safe": False, "order_ids": parsed["order_ids"],
                  "found_tp": len(after_tp), "found_sl": len(after_sl),
                  "position_unprotected": not after_tp or not after_sl},
        )
    placed_tp_price = _conditional_trigger_price(after_tp[0])
    placed_sl_price = _conditional_trigger_price(after_sl[0])
    if placed_tp_price != tp_level or placed_sl_price != sl_level:
        return make_failure(
            operation, exchange, account, "PROTECTION_NOT_VERIFIED",
            "The live range order does not match the requested trigger prices.",
            data={"retry_safe": False,
                  "expected_tp_price": _plain_decimal(tp_level),
                  "live_tp_price": _plain_decimal(placed_tp_price) if placed_tp_price is not None else None,
                  "expected_sl_price": _plain_decimal(sl_level),
                  "live_sl_price": _plain_decimal(placed_sl_price) if placed_sl_price is not None else None},
        )
    placed_oid = str(after_tp[0].get("orderId") or after_tp[0].get("oid") or "")
    is_oco = bool(after_tp[0].get("is_range_leg"))

    min_notional_note = _protection_min_notional_note(
        market, covered, max(tp_level, sl_level), label)
    kind_word = "native OCO range order" if is_oco else "pair of conditionals"
    message = (
        f"{label} set at {_plain_decimal(quantized_price)} as a "
        f"{kind_word}. It triggers {'at or above' if trigger_above else 'at or below'} "
        f"{_plain_decimal(quantized_price)} and closes the {position_side} "
        f"position with a {closing_side} order (reduce-only). The "
        f"{other_label} is at {_plain_decimal(sl_level if is_tp else tp_level)}."
        + discrepancy_note
        + (f" {min_notional_note}" if min_notional_note else "")
    )
    return make_success(
        operation, exchange, account,
        position_action=CanonicalPositionActionResult(
            operation=operation,
            symbol=_display_symbol(symbol),
            verified=True,
            price=_plain_decimal(quantized_price),
            removed=False,
            current_side=current_side,
            current_size=current_size_text,
            exchange_order_id=placed_oid or None,
            message=message,
        ),
    )


def plan_action_is_replace_range(plan: Mapping[str, Any]) -> bool:
    """True when the plan replaces an existing native range order."""
    return str(plan.get("action") or "") == "replace_range"


def _range_order_rows_for_oid(
    protection: Mapping[str, List[Dict[str, Any]]],
    oid: str,
) -> List[Dict[str, Any]]:
    """Every leg of the range order with this order id."""
    rows: List[Dict[str, Any]] = []
    for bucket in ("tp", "sl"):
        for row in protection.get(bucket) or []:
            if str(row.get("orderId") or row.get("oid") or "") == oid:
                rows.append(row)
    return rows


def _range_levels_from_rows(
    rows: List[Dict[str, Any]],
) -> Optional[Tuple[Decimal, Decimal]]:
    """The ``(take profit level, stop loss level)`` of a range order."""
    tp_level: Optional[Decimal] = None
    sl_level: Optional[Decimal] = None
    for row in rows:
        price = _conditional_trigger_price(row)
        if price is None or price <= 0:
            continue
        if row.get("leg_bucket") == "tp":
            tp_level = price
        elif row.get("leg_bucket") == "sl":
            sl_level = price
    if tp_level is None or sl_level is None:
        return None
    return tp_level, sl_level


def _range_order_is_long(rows: List[Dict[str, Any]]) -> Optional[bool]:
    """Whether the range order collars a LONG position."""
    for row in rows:
        side = _range_order_position_side(row)
        if side is not None:
            return side == "long"
    return None


def _range_limit_prices_from_rows(
    rows: List[Dict[str, Any]],
) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    """The optional limit prices of a range order's two legs.

    The limit price belongs to the LEG, not to the level, so it is read
    from the leg's own row: a take-profit leg keeps its own limit price and
    a stop-loss leg keeps its own.
    """
    tp_limit: Optional[Decimal] = None
    sl_limit: Optional[Decimal] = None
    for row in rows:
        trigger = row.get("trigger")
        limit = None
        if isinstance(trigger, Mapping):
            limit = trigger.get("limit")
        if limit is None:
            limit = row.get("limitPrice")
        if limit is None:
            continue
        value = _decimal(limit)
        if value <= 0:
            continue
        if row.get("leg_bucket") == "tp":
            tp_limit = value
        elif row.get("leg_bucket") == "sl":
            sl_limit = value
    return tp_limit, sl_limit


def _restore_range_protection(
    credentials: Mapping[str, str],
    cancelled_rows: List[Dict[str, Any]],
    symbol: str,
    isolated: bool,
    position_side: str,
) -> Optional[bool]:
    """Put back the protection that was cancelled before a failed replace.

    A native range order is restored as a pair of standalone conditionals,
    because the range order itself was the thing that failed to be
    re-placed. Returns ``True`` when everything was restored, ``False``
    when something was lost and ``None`` when there was nothing to restore.
    """
    if not cancelled_rows:
        return None
    results: List[bool] = []
    for row in cancelled_rows:
        for leg in _range_order_legs(row, position_side) or [row]:
            price = _conditional_trigger_price(leg)
            above = _conditional_is_above(leg)
            if price is None or price <= 0 or above is None:
                continue
            kind = "tp" if leg.get("leg_bucket") == "tp" else "st"
            results.append(bool(_restore_protection(
                credentials, kind, symbol, _protection_size_of(leg),
                price, above, isolated) is True))
    if not results:
        return None
    return all(results)


def _protection_plan(
    operation: str,
    is_tp: bool,
    requested_price: Decimal,
    position_side: str,
    abs_size: Decimal,
    protection: Mapping[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Decide what a set-TP / set-SL request means for the live protection.

    The rules, in the order the agent applies them:

    ``remove``
        the requested price is 0 - remove ONLY the requested protection and
        leave the other one exactly as it is (standalone protection stays
        standalone; an OCO loses one leg and the other leg must survive as
        a standalone conditional).

    ``noop``
        the requested protection already exists at the requested trigger
        price with the right direction and the right quantity - nothing to
        do. This is the idempotent case.

    ``create``
        there is NO protection at all for the requested leg - place a
        standalone conditional.

    ``convert``
        the requested leg does not exist but the OTHER leg does - replace
        the other leg's standalone conditional with a native RANGE / OCO
        that carries both legs. This is the standalone-to-OCO conversion.

    ``replace``
        the requested leg already exists and its trigger price (or its
        direction) must change - replace it.

    ``replace_range``
        the requested leg is part of a native OCO and its trigger price
        must change - cancel the OCO and place a new OCO with the
        requested leg at the new price and the other leg at ITS existing
        price, its type and its direction preserved.

    The quantities matter: a conversion or a replacement never silently
    changes how much is protected. The protected quantity is the MINIMUM
    of the two legs' quantities, so an intentionally partial protection is
    preserved, and a discrepancy is REPORTED rather than silently resolved.
    """
    target_bucket = "tp" if is_tp else "sl"
    other_bucket = "sl" if is_tp else "tp"
    target_rows = list(protection.get(target_bucket) or [])
    other_rows = list(protection.get(other_bucket) or [])

    if requested_price == 0:
        return {"action": "remove", "target_bucket": target_bucket,
                "other_bucket": other_bucket,
                "target_rows": target_rows, "other_rows": other_rows}

    # ---- is the requested protection ALREADY correct? ---------------
    for row in target_rows:
        price = _conditional_trigger_price(row)
        above = _conditional_is_above(row)
        if price is None or above is None:
            continue
        if price != requested_price:
            continue
        if above != _protection_trigger_direction("tp" if is_tp else "st", position_side):
            continue
        covered = _protection_size_of(row)
        if covered == abs_size:
            return {"action": "noop", "target_bucket": target_bucket,
                    "other_bucket": other_bucket, "row": row,
                    "target_rows": target_rows, "other_rows": other_rows}
        # The trigger is right but the quantity is not: the protection is
        # smaller than the position, which is an INTENTIONALLY PARTIAL
        # protection. It is never silently increased.
        return {"action": "noop_partial", "target_bucket": target_bucket,
                "other_bucket": other_bucket, "row": row,
                "covered_size": covered, "target_rows": target_rows,
                "other_rows": other_rows,
                "note": (
                    f"The {target_bucket.upper()} already triggers at "
                    f"{_plain_decimal(requested_price)} but only covers "
                    f"{_plain_decimal(covered)} of the "
                    f"{_plain_decimal(abs_size)} position. That partial "
                    f"protection was left unchanged."
                )}

    # ---- the requested leg does NOT exist ----------------------------
    if not target_rows:
        if not other_rows:
            return {"action": "create", "target_bucket": target_bucket,
                    "other_bucket": other_bucket,
                    "target_rows": target_rows, "other_rows": other_rows}
        other = other_rows[0]
        other_price = _conditional_trigger_price(other)
        other_above = _conditional_is_above(other)
        if other_price is None or other_above is None:
            return {"action": "create", "target_bucket": target_bucket,
                    "other_bucket": other_bucket,
                    "target_rows": target_rows, "other_rows": other_rows,
                    "note": ("The other protection's trigger could not be "
                             "read, so a standalone conditional was used.")}
        other_size = _protection_size_of(other)
        # The conversion preserves the EXISTING leg's quantity exactly. It is
        # never clamped to the position size and never increased: an
        # intentionally partial protection survives the conversion as it
        # was, and any difference from the position size is REPORTED.
        covered = other_size
        discrepancy: Optional[Decimal] = None
        if other_size != abs_size:
            discrepancy = abs(other_size - abs_size)
        # Which collar level does each leg occupy?
        tp_level, sl_level = _range_levels_for(
            position_side, requested_price, other_price, requested_is_tp=is_tp)
        return {"action": "convert", "target_bucket": target_bucket,
                "other_bucket": other_bucket, "other_row": other,
                "other_price": other_price, "other_above": other_above,
                "covered_size": covered,
                "quantity_discrepancy": discrepancy,
                "target_rows": target_rows, "other_rows": other_rows,
                "tp_level": tp_level, "sl_level": sl_level}

    # ---- the requested leg EXISTS and must change ---------------------
    target = target_rows[0]
    if target.get("is_range_leg"):
        # It is one leg of a native OCO: the range must be REPLACED, with
        # the other leg's price, type and direction preserved.
        other_leg = next(
            (r for r in other_rows if str(r.get("orderId") or "") ==
             str(target.get("orderId") or "")), None)
        if other_leg is not None:
            other_price = _conditional_trigger_price(other_leg)
            other_above = _conditional_is_above(other_leg)
            if other_price is not None and other_above is not None:
                tp_level, sl_level = _range_levels_for(
                    position_side, requested_price, other_price,
                    requested_is_tp=is_tp)
                covered = _protection_size_of(target)
                discrepancy = None
                if covered != abs_size:
                    discrepancy = abs(covered - abs_size)
                return {"action": "replace_range", "target_bucket": target_bucket,
                        "other_bucket": other_bucket, "row": target,
                        "other_row": other_leg,
                        "other_price": other_price, "other_above": other_above,
                        "covered_size": covered,
                        "quantity_discrepancy": discrepancy,
                        "target_rows": target_rows, "other_rows": other_rows,
                        "tp_level": tp_level, "sl_level": sl_level}
        # The OCO's other leg could not be read: fall back to replacing the
        # standalone conditional of the requested leg only.
        return {"action": "replace", "target_bucket": target_bucket,
                "other_bucket": other_bucket, "row": target,
                "target_rows": target_rows, "other_rows": other_rows,
                "note": ("The other leg of the range order could not be "
                         "read, so only the requested protection was "
                         "replaced.")}

    # The replacement preserves the existing protection's quantity exactly:
    # it is never silently increased and never silently reduced.
    covered = _protection_size_of(target)
    discrepancy = None
    if covered != abs_size:
        discrepancy = abs(covered - abs_size)
    return {"action": "replace", "target_bucket": target_bucket,
            "other_bucket": other_bucket, "row": target,
            "covered_size": covered, "quantity_discrepancy": discrepancy,
            "target_rows": target_rows, "other_rows": other_rows}


def _range_levels_for(
    position_side: str,
    requested_price: Decimal,
    other_price: Decimal,
    requested_is_tp: bool = True,
) -> tuple[Decimal, Decimal]:
    """The two collar levels of a range order, and which leg is which.

    The two levels are returned as ``(tp_level, sl_level)`` and are always
    ordered lower/upper on the wire.

    ``requested_is_tp`` says which leg the REQUESTED price belongs to. That
    matters because the leg a price represents depends on the position
    direction, and the request may be for either leg:

        long  -> the upper level is the take profit, the lower the stop
        short -> the lower level is the take profit, the upper the stop

    So for a LONG with the stop loss requested, the REQUESTED price is the
    LOWER level and the OTHER price (the existing take profit) is the
    upper one - the opposite of the case where the take profit is
    requested.
    """
    # First: which LEG does each price belong to?
    if requested_is_tp:
        tp_price, sl_price = requested_price, other_price
    else:
        tp_price, sl_price = other_price, requested_price
    # Second: for a SHORT the take profit is the LOWER level and the stop
    # loss the UPPER one - the mirror of the long case. The prices do not
    # move; the LEVELS they occupy do.
    #
    # For a LONG the take profit is above the stop loss, so a take profit
    # BELOW the stop loss is impossible: the two levels are crossed and
    # must be swapped.
    if position_side == "short":
        if tp_price < sl_price:
            tp_price, sl_price = tp_price, sl_price
        else:
            tp_price, sl_price = sl_price, tp_price
    else:
        if tp_price > sl_price:
            tp_price, sl_price = tp_price, sl_price
        else:
            tp_price, sl_price = sl_price, tp_price
    return tp_price, sl_price


def _bulk_conditional_action(
    *,
    kind: str,
    symbol: str,
    size: Decimal,
    threshold: Decimal,
    trigger_above: bool,
    isolated: bool,
) -> Dict[str, Any]:
    """Build a native Bulk conditional action (``tp`` / ``st``).

    ``d`` is the TRIGGER DIRECTION: ``true`` fires at/above the threshold,
    ``false`` fires at/below it. This is what the exchange reads it as, and
    it is confirmed both by Bulk's docs and by a live testnet check - a
    conditional only rests when its trigger sits on the side of the mark
    that has not been reached yet, and it fires the moment that side is
    crossed.

    The official bulk-keychain SDK names the same field ``is_buy``, which is
    misleading: Bulk gives each action type its own meaning for ``d`` (for
    ``rng`` it is the position direction), and for ``st``/``tp`` it selects
    the trigger direction. The exchange executes a fired conditional as a
    reduce-only close against the position, so the executed side is always
    protective regardless of the trigger direction.

    ``size`` is sent as an absolute quantity: the wire field is an unsigned
    fixed-point number, so the closing side is expressed by the exchange
    through the reduce-only routing, not by a sign on the size.

    MEASURED on Bulk testnet: when a conditional fires, the exchange
    submits its own reduce-only market order and chooses the closing side
    ITSELF - ``side: "sell"`` for a long position and ``side: "buy"`` for
    a short position, in all four long/short x TP/SL combinations,
    independent of ``d``. The trigger direction therefore selects WHEN
    the protection fires, and the exchange derives WHICH SIDE closes the
    position. That is why the two must stay separate: the agent supplies
    the trigger direction, and the closing side is the exchange's job.

    A protective conditional must trigger against the position, never with
    it: a long takes profit above and stops below, a short is the mirror.
    """
    row = {
        "c": symbol,
        "d": bool(trigger_above),
        "sz": float(abs(size)),
        "tr": float(threshold),
        "lim": None,
        "i": bool(isolated),
    }
    return {kind: row}


def _restore_protection(
    credentials: Mapping[str, str],
    kind: str,
    symbol: str,
    size: Decimal,
    threshold: Optional[Decimal],
    trigger_above: bool,
    isolated: bool,
) -> Optional[bool]:
    """Re-place a protection order that was cancelled by a failed update.

    Returns:
        ``True``  - the replacement was accepted.
        ``False`` - there was a previous protection to restore and the
                    restore FAILED (the position lost this protection).
        ``None``  - there was nothing to restore (no previous protection
                    existed), so nothing was lost and nothing was restored.

    The ``None`` case matters: reporting it as a failure made the caller
    claim the position was UNPROTECTED even when no protection had ever
    been cancelled.
    """
    if threshold is None or threshold <= 0:
        # No previous protection existed -> nothing was cancelled, so
        # nothing can be lost. Distinguish this from a failed restore.
        return None
    action = _bulk_conditional_action(
        kind=kind, symbol=symbol, size=size,
        threshold=threshold, trigger_above=trigger_above, isolated=isolated,
    )
    try:
        response = _submit_order(credentials, [action])
    except Exception:  # noqa: BLE001
        return False
    parsed = _position_action_status(response)
    return parsed["classification"] != "rejected"


def _reason_suffix(parsed: Mapping[str, Any]) -> str:
    """The exchange's own rejection reason, appended to a message.

    Bulk states the reason inside the status payload (for example
    ``rejectedRiskLimit`` with a ``reason`` string, or a transaction-level
    ``error`` with a ``message``). Reporting it verbatim is what makes a
    rejection diagnosable instead of a bare "Bulk rejected the order".
    """
    reasons = [str(r).strip() for r in (parsed or {}).get("reasons") or [] if str(r).strip()]
    if not reasons:
        return ""
    return " Bulk said: " + "; ".join(dict.fromkeys(reasons))


def _unprotected_note(restored: Optional[bool], had_previous: bool, label: str) -> str:
    """Whether the position lost its protection, stated honestly.

    ``restored`` is the three-state result of :func:`_restore_protection`:

    * ``None``  - there was no previous protection, so nothing was
                  cancelled and nothing was lost.
    * ``True``  - the previous protection was put back.
    * ``False`` - there WAS a previous protection, it was cancelled, and it
                  could NOT be put back: the position lost it.

    Only the last case may claim the position is unprotected, and it must
    name which protection was lost (Take Profit vs Stop Loss).
    """
    if restored is True:
        return ""
    if restored is None:
        # No previous protection existed -> nothing was lost.
        return ""
    if not had_previous:
        return ""
    return f" The previous {label} was cancelled and could NOT be restored, so the position is currently UNPROTECTED."


def _protection_min_notional_note(
    market: Mapping[str, Any], size: Decimal, threshold: Decimal, kind_label: str
) -> Optional[str]:
    """Whether a protective conditional would breach the minimum notional.

    Bulk publishes ``minNotional`` per market in ``exchangeInfo``. It is
    enforced on ordinary (non-reduce-only) orders - the production order
    history shows "notional 21.27 too small, < minimum 50" - but it is NOT
    enforced on conditional orders: a testnet take profit whose notional was
    32.00 against a 40.00 minimum rested without complaint, and every
    conditional carries ``reduceOnly: true``.

    Because the exemption is only observed (not documented), the check is
    advisory: it warns instead of blocking, so a valid protective order is
    never refused on the strength of an inferred rule.
    """
    raw_min = market.get("minNotional")
    if raw_min is None:
        return None
    try:
        minimum = _decimal(raw_min)
    except Exception:  # noqa: BLE001 - unparsable metadata is not fatal
        return None
    if minimum <= 0:
        return None
    notional = abs(size) * abs(threshold)
    if notional >= minimum:
        return None
    return (
        f"The {kind_label} notional {_plain_decimal(notional)} is below the market's "
        f"minimum notional {_plain_decimal(minimum)}. Bulk does not enforce "
        f"minNotional on reduce-only conditional orders, so this was submitted "
        f"anyway - but the exchange may reject it."
    )


def _bulk_protection_action(
    credentials: Mapping[str, str], account: str, operation: str, request: Mapping[str, Any]
) -> CanonicalResponse:
    """Create, replace or remove a native Bulk take-profit / stop-loss.

    Uses Bulk's own conditional orders (``tp`` / ``st``) on the exchange's
    trigger book. A price of ``0`` removes only the requested protection and
    leaves the other one untouched.
    """
    is_tp = operation == "set_tp"
    kind = "tp" if is_tp else "st"
    label = "Take Profit" if is_tp else "Stop Loss"
    other_label = "Stop Loss" if is_tp else "Take Profit"

    requested = str(request.get("symbol") or "").strip()
    if not requested:
        return make_failure(operation, name, account, "MISSING_SYMBOL", "Symbol is required for position action.")

    raw_price = request.get("price")
    price_text = str(raw_price if raw_price is not None else "").strip().replace(",", "")
    if price_text == "":
        return make_failure(
            operation, name, account,
            "INVALID_TP_PRICE" if is_tp else "INVALID_SL_PRICE",
            f"{label} price must be numeric and non-negative.",
        )
    try:
        requested_price = Decimal(price_text)
    except (InvalidOperation, ValueError, TypeError):
        return make_failure(
            operation, name, account,
            "INVALID_TP_PRICE" if is_tp else "INVALID_SL_PRICE",
            f"{label} price must be numeric and non-negative.",
        )
    if requested_price < 0:
        return make_failure(
            operation, name, account,
            "INVALID_TP_PRICE" if is_tp else "INVALID_SL_PRICE",
            f"{label} price must be numeric and non-negative.",
        )

    try:
        market = _find_market(credentials, requested)
    except Exception:  # noqa: BLE001
        return make_failure(operation, name, account, "UNKNOWN_SYMBOL", f"Bulk market {requested!r} was not found.")
    symbol = str(market.get("symbol") or "").strip()
    if not symbol:
        return make_failure(operation, name, account, "UNKNOWN_SYMBOL", "Bulk market row has no symbol.")

    try:
        before_account = _validate_close_snapshot(credentials, account, _live_account(credentials))
    except PermissionError as exc:
        return make_failure(operation, name, account, "ACCOUNT_IDENTITY_INVALID", sanitize_error_message(str(exc)))
    except Exception as exc:  # noqa: BLE001
        return make_failure(operation, name, account, "ACCOUNT_SNAPSHOT_INVALID", sanitize_error_message(str(exc)))

    positions = _position_rows(before_account, symbol)
    if not positions:
        return make_failure(operation, name, account, "POSITION_NOT_FOUND", f"No open Bulk position for {symbol} in account {account!r}.")
    if len(positions) != 1:
        return make_failure(operation, name, account, "AMBIGUOUS_POSITION", f"Multiple open Bulk rows match {symbol}; refusing to choose a lane.")
    position = positions[0]
    size = _decimal(position.get("size"))
    if size == 0:
        return make_failure(operation, name, account, "POSITION_NOT_FOUND", f"No open Bulk position for {symbol} in account {account!r}.")
    if not isinstance(position.get("iso"), bool):
        return make_failure(operation, name, account, "POSITION_ROUTING_UNKNOWN", "Bulk position snapshot omitted its base/isolated routing flag.")
    isolated = position["iso"]
    if isolated and not str(position.get("isoPubkey") or "").strip():
        return make_failure(operation, name, account, "POSITION_ROUTING_UNKNOWN", "Bulk isolated position omitted isoPubkey; refusing to route a protection order.")

    position_side = "long" if size > 0 else "short"
    abs_size = abs(size)

    increment = _decimal(market.get("sizeIncrement", market.get("lotSize")), "0")
    precision_raw = market.get("sizeDecimals")
    if increment <= 0 or precision_raw is None:
        return make_failure(operation, name, account, "MARKET_SIZE_METADATA_MISSING", "Bulk market omitted valid size increment/precision metadata.")
    try:
        precision = int(precision_raw)
    except (ValueError, TypeError):
        return make_failure(operation, name, account, "MARKET_SIZE_METADATA_INVALID", "Bulk market sizeDecimals is invalid.")
    precision_step = Decimal(1).scaleb(-precision)
    if precision < 0 or abs_size % increment != 0 or abs_size % precision_step != 0:
        return make_failure(operation, name, account, "POSITION_SIZE_INVALID", "Live Bulk position size does not conform to market increment/precision.")

    tick_raw = market.get("tickSize")
    tick = _decimal(tick_raw, "0") if tick_raw is not None else Decimal("0")
    if tick <= 0:
        return make_failure(operation, name, account, "MARKET_TICK_METADATA_MISSING", "Bulk market omitted a valid tick size.")

    protection = _protection_rows_for_position(
        credentials, before_account, symbol, isolated, position_side
    )
    target_bucket = "tp" if is_tp else "sl"
    other_bucket = "sl" if is_tp else "tp"
    existing_rows = list(protection.get(target_bucket) or [])
    other_rows = list(protection.get(other_bucket) or [])
    if len(existing_rows) > 1:
        return make_failure(operation, name, account, "AMBIGUOUS_PROTECTION_STATE", f"Multiple matching {label} orders were found.")

    current_side = position_side
    current_size_text = _plain_decimal(abs_size)

    # The plan says what the request MEANS for the live protection: create a
    # standalone conditional, convert a standalone one into a native OCO,
    # replace a leg, replace a whole range, remove one leg, or do nothing
    # because the protection is already correct.
    plan = _protection_plan(
        operation, is_tp, requested_price, position_side, abs_size, protection)
    plan_action = str(plan.get("action") or "create")

    def _action_result(**kwargs: Any) -> CanonicalPositionActionResult:
        return CanonicalPositionActionResult(
            operation=operation,
            symbol=_display_symbol(symbol),
            **kwargs,
        )

    # ---- Removal (price == 0) -------------------------------------------
    if requested_price == 0:
        if not existing_rows:
            return make_success(
                operation, name, account,
                position_action=_action_result(
                    verified=True, removed=False, current_side=current_side,
                    current_size=current_size_text,
                    message=(
                        f"No {label} was set for the {position_side} position, so "
                        f"nothing was removed and no other protection was touched."
                    ),
                ),
            )
        target = existing_rows[0]
        oid = str(target.get("orderId") or target.get("oid") or "").strip()
        if not oid:
            return make_failure(operation, name, account, "PROTECTION_ORDER_ID_MISSING", f"The live {label} order has no order id to cancel.")

        # A native OCO carries BOTH legs in ONE order: removing one leg means
        # cancelling the range order, and the OTHER leg has to be put back
        # as a standalone conditional so the position keeps its protection.
        is_range_leg = bool(target.get("is_range_leg"))
        surviving_leg = None
        if is_range_leg:
            surviving_leg = next(
                (r for r in other_rows
                 if str(r.get("orderId") or "") == oid), None)

        try:
            response = _submit_order(credentials, [{"cx": {"c": symbol, "oid": oid}}])
        except Exception as exc:  # noqa: BLE001 - outcome may be unknown
            return make_failure(
                operation, name, account, "PROTECTION_REMOVAL_UNCERTAIN",
                "Bulk did not confirm the cancellation. No automatic retry was made.",
                data={"retry_safe": False, "order_id": oid, "error_type": type(exc).__name__},
            )
        parsed = _position_action_status(response)
        if parsed["classification"] == "rejected":
            return make_failure(
                operation, name, account, "PROTECTION_REMOVAL_REJECTED",
                f"Bulk rejected the {label} cancellation." + _reason_suffix(parsed),
                data={"order_ids": parsed["order_ids"], "bulk_reasons": parsed["reasons"]},
            )

        # The other leg of a cancelled OCO has to be restored as a
        # standalone conditional, otherwise the position loses it.
        restored = None
        if is_range_leg and surviving_leg is not None:
            leg_price = _conditional_trigger_price(surviving_leg)
            leg_above = _conditional_is_above(surviving_leg)
            leg_kind = "tp" if surviving_leg.get("leg_bucket") == "tp" else "st"
            if leg_price is not None and leg_price > 0 and leg_above is not None:
                restored = _restore_protection(
                    credentials, leg_kind, symbol,
                    _protection_size_of(surviving_leg), leg_price,
                    leg_above, isolated)

        try:
            after_account = _validate_close_snapshot(credentials, account, _live_account(credentials))
            after_protection = _protection_rows_for_position(
                credentials, after_account, symbol, isolated, position_side
            )
        except Exception as exc:  # noqa: BLE001
            return make_failure(
                operation, name, account, "PROTECTION_VERIFICATION_UNAVAILABLE",
                f"Bulk returned a response but a valid, account-bound snapshot could not verify the {label} removal; no retry was made.",
                data={"retry_safe": False, "order_id": oid, "verification_error": sanitize_error_message(str(exc))},
            )
        after_rows = list(after_protection.get(target_bucket) or [])
        still_present = any(str(r.get("orderId") or r.get("oid") or "") == oid for r in after_rows)
        after_other = list(after_protection.get(other_bucket) or [])
        other_preserved = len(after_other) >= len(other_rows)
        if still_present:
            return make_failure(
                operation, name, account, "PROTECTION_REMOVAL_NOT_VERIFIED",
                f"The {label} order is still present after the cancellation.",
                data={"retry_safe": False, "order_id": oid},
            )
        if is_range_leg and surviving_leg is not None and not after_other:
            return make_failure(
                operation, name, account, "PROTECTION_RESTORE_FAILED",
                f"The {label} was removed from the range order, but the "
                f"{other_label} could not be restored as a standalone "
                f"protection."
                + _unprotected_note(restored, True, other_label),
                data={"retry_safe": False, "order_id": oid,
                      "previous_protection_restored": restored,
                      "position_unprotected": restored is False},
            )
        if not other_preserved:
            return make_failure(
                operation, name, account, "PROTECTION_STATE_CHANGED",
                f"The {other_label} was affected by the {label} removal.",
                data={"retry_safe": False, "order_id": oid},
            )
        message = (
            f"{label} removed. The {other_label} was left untouched, so the "
            f"{position_side} position is still protected by it."
        )
        if is_range_leg and surviving_leg is not None:
            message = (
                f"{label} removed from the range order. The {other_label} was "
                f"re-placed as a standalone protection at its own trigger "
                f"price, so the {position_side} position is still protected "
                f"by it."
            )
            if restored is False:
                message += (
                    f" The {other_label} could NOT be restored, so the "
                    f"position is currently UNPROTECTED."
                )
        return make_success(
            operation, name, account,
            position_action=_action_result(
                verified=True, removed=True, current_side=current_side,
                current_size=current_size_text, exchange_order_id=oid,
                message=message,
            ),
        )

    # ---- Create / replace -----------------------------------------------
    quantized_price = (requested_price / tick).to_integral_value(rounding=ROUND_DOWN) * tick
    if quantized_price <= 0:
        return make_failure(operation, name, account, "TP_PRICE_BELOW_TICK" if is_tp else "SL_PRICE_BELOW_TICK", f"{label} price is below the market tick size.")

    # A protective conditional must trigger against the position, never with
    # it: a long takes profit above / stops below, a short is the mirror.
    #
    # The trigger direction (``d`` on the wire) and the closing side are two
    # different questions and are computed separately. Conflating them is
    # what produced inverted take-profits.
    trigger_above = _protection_trigger_direction(kind, position_side)
    closing_side = _protection_closing_side(position_side)

    # A conditional whose trigger is already satisfied fires the moment it is
    # submitted and is then cancelled as IOC, so it would never protect the
    # position. Refuse rather than place an order that cannot work.
    #
    # The trigger is compared against the MARK price (Bulk conditions on the
    # fair/mark price, not the last trade), so the mark is what matters here -
    # not the position's entry price.
    reference_price = _decimal(position.get("fairPrice") or 0)
    if reference_price <= 0:
        reference_price = _decimal(position.get("price") or 0)
    if reference_price > 0:
        if trigger_above and quantized_price <= reference_price:
            return make_failure(
                operation, name, account,
                "TP_PRICE_NOT_ABOVE_MARK" if is_tp else "SL_PRICE_NOT_BELOW_MARK",
                f"A {label} must be placed beyond the current mark price "
                f"({_plain_decimal(reference_price)}); Bulk fires a satisfied trigger immediately.",
            )
        if not trigger_above and quantized_price >= reference_price:
            return make_failure(
                operation, name, account,
                "TP_PRICE_NOT_ABOVE_MARK" if is_tp else "SL_PRICE_NOT_BELOW_MARK",
                f"A {label} must be placed beyond the current mark price "
                f"({_plain_decimal(reference_price)}); Bulk fires a satisfied trigger immediately.",
            )

    # ---- the idempotent case ------------------------------------------
    if plan_action in ("noop", "noop_partial"):
        row = plan.get("row") or {}
        oid = str(row.get("orderId") or row.get("oid") or "")
        message = (
            f"{label} is already set at {_plain_decimal(quantized_price)} "
            f"and triggers {'at or above' if trigger_above else 'at or below'} "
            f"it, so nothing was changed."
        )
        if plan_action == "noop_partial":
            message = str(plan.get("note") or message)
        return make_success(
            operation, name, account,
            position_action=_action_result(
                verified=True, price=_plain_decimal(quantized_price), removed=False,
                current_side=current_side, current_size=current_size_text,
                exchange_order_id=oid or None, message=message,
            ),
        )

    # ---- the OCO cases -------------------------------------------------
    # A native range order carries BOTH legs in ONE order, so it is
    # cancelled and re-placed as a whole. The OTHER leg keeps its trigger
    # price, its type and its direction.
    if plan_action in ("convert", "replace_range"):
        return _apply_range_protection(
            credentials, account, operation, name, symbol, isolated,
            position_side, abs_size, plan, quantized_price,
            trigger_above, closing_side, label, other_label, is_tp,
            current_side, current_size_text, tick, market,
        )

    actions: list[Mapping[str, Any]] = []
    # The previous protection, captured before it is cancelled, so a failed
    # replacement can restore it instead of leaving the position unprotected.
    replaced_oid = ""
    replaced_price: Optional[Decimal] = None
    if existing_rows:
        # Replace: cancel the previous conditional first so the update never
        # leaves a duplicate protection behind.
        #
        # A cancel-and-create in ONE batch is NOT atomic: measured on Bulk
        # testnet on 2026-11-29, a batch that cancelled a conditional and
        # then placed a rejected order DID cancel the conditional and DID
        # fail the second action. So the two are kept in SEPARATE
        # transactions, and the replacement is only submitted after the
        # cancellation has been confirmed - which minimises the protection
        # gap without pretending the batch is atomic.
        target = existing_rows[0]
        old_oid = str(target.get("orderId") or target.get("oid") or "").strip()
        if not old_oid:
            return make_failure(operation, name, account, "PROTECTION_ORDER_ID_MISSING", f"The live {label} order has no order id to cancel.")
        replaced_oid = old_oid
        replaced_price = _conditional_trigger_price(target)
        try:
            cancel_response = _submit_order(credentials, [{"cx": {"c": symbol, "oid": old_oid}}])
        except Exception as exc:  # noqa: BLE001
            return make_failure(
                operation, name, account, "PROTECTION_REPLACEMENT_UNCERTAIN",
                "Bulk did not confirm the previous cancellation. No automatic retry was made.",
                data={"retry_safe": False, "order_id": old_oid, "error_type": type(exc).__name__},
            )
        cancel_parsed = _position_action_status(cancel_response)
        if cancel_parsed["classification"] == "rejected":
            return make_failure(
                operation, name, account, "PROTECTION_REPLACEMENT_REJECTED",
                f"Bulk rejected the replacement of the existing {label}."
                + _reason_suffix(cancel_parsed),
                data={"order_ids": cancel_parsed["order_ids"], "bulk_reasons": cancel_parsed["reasons"]},
            )

    action = _bulk_conditional_action(
        kind=kind, symbol=symbol, size=abs_size,
        threshold=quantized_price, trigger_above=trigger_above, isolated=isolated,
    )
    actions.append(action)
    min_notional_note = _protection_min_notional_note(
        market, abs_size, quantized_price, label
    )
    try:
        response = _submit_order(credentials, actions)
    except Exception as exc:  # noqa: BLE001 - outcome may be unknown
        restored = _restore_protection(
            credentials, kind, symbol, abs_size, replaced_price, trigger_above, isolated
        )
        unprotected = bool(replaced_oid) and restored is False
        return make_failure(
            operation, name, account, "PROTECTION_SUBMISSION_UNCERTAIN",
            f"Bulk did not confirm the {label} submission. No automatic retry was made."
            + _unprotected_note(restored, bool(replaced_oid), label),
            data={
                "retry_safe": False,
                "requested_price": _plain_decimal(quantized_price),
                "error_type": type(exc).__name__,
                "previous_protection_restored": restored,
                "position_unprotected": unprotected,
            },
        )
    parsed = _position_action_status(response)
    if parsed["classification"] == "rejected":
        restored = _restore_protection(
            credentials, kind, symbol, abs_size, replaced_price, trigger_above, isolated
        )
        unprotected = bool(replaced_oid) and restored is False
        return make_failure(
            operation, name, account, "PROTECTION_REJECTED",
            f"Bulk rejected the {label} order."
            + _reason_suffix(parsed)
            + _unprotected_note(restored, bool(replaced_oid), label),
            data={
                "order_ids": parsed["order_ids"],
                "requested_price": _plain_decimal(quantized_price),
                "previous_protection_restored": restored,
                "position_unprotected": unprotected,
                "bulk_reasons": parsed["reasons"],
                "native_statuses": parsed["statuses"],
            },
        )

    try:
        after_account = _validate_close_snapshot(credentials, account, _live_account(credentials))
        after_protection = _protection_rows_for_position(
            credentials, after_account, symbol, isolated, position_side
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation, name, account, "PROTECTION_VERIFICATION_UNAVAILABLE",
            f"Bulk returned a response but a valid, account-bound snapshot could not verify the {label}; no retry was made.",
            data={"retry_safe": False, "order_ids": parsed["order_ids"], "verification_error": sanitize_error_message(str(exc))},
        )
    after_rows = list(after_protection.get(target_bucket) or [])
    if len(after_rows) != 1:
        unprotected = len(after_rows) == 0 and bool(replaced_oid)
        return make_failure(
            operation, name, account, "PROTECTION_NOT_VERIFIED",
            f"Expected exactly one {label} order after the update but found {len(after_rows)}."
            + (" The position is currently UNPROTECTED." if unprotected else ""),
            data={
                "retry_safe": False,
                "order_ids": parsed["order_ids"],
                "position_unprotected": unprotected,
                "found_count": len(after_rows),
            },
        )
    placed = after_rows[0]
    placed_price = _conditional_trigger_price(placed)
    placed_above = _conditional_is_above(placed)
    placed_oid = str(placed.get("orderId") or placed.get("oid") or "")
    price_matches = placed_price is not None and placed_price == quantized_price
    direction_matches = placed_above is None or placed_above == trigger_above
    if not price_matches or not direction_matches:
        return make_failure(
            operation, name, account, "PROTECTION_NOT_VERIFIED",
            f"The live {label} order does not match the requested price and direction.",
            data={
                "retry_safe": False,
                "order_id": placed_oid,
                "expected_price": _plain_decimal(quantized_price),
                "live_price": _plain_decimal(placed_price) if placed_price is not None else None,
                "expected_trigger_above": trigger_above,
                "live_trigger_above": placed_above,
            },
        )
    other_after = list(after_protection.get("sl" if is_tp else "tp") or [])
    if len(other_after) != len(other_rows):
        return make_failure(
            operation, name, account, "PROTECTION_STATE_CHANGED",
            f"The {other_label} was affected by the {label} update.",
            data={"retry_safe": False, "order_id": placed_oid},
        )
    return make_success(
        operation, name, account,
        position_action=_action_result(
            verified=True, price=_plain_decimal(quantized_price), removed=False,
            current_side=current_side, current_size=current_size_text,
            exchange_order_id=placed_oid or None,
            message=(
                f"{label} updated. It triggers {'at or above' if trigger_above else 'at or below'} "
                f"{_plain_decimal(quantized_price)} and closes the {position_side} position "
                f"with a {closing_side} order (reduce-only)."
                + (f" {min_notional_note}" if min_notional_note else "")
            ),
        ),
    )


def _protection_size_of(row: Mapping[str, Any]) -> Decimal:
    """The absolute quantity a resting conditional covers."""
    raw = row.get("size") if row.get("size") is not None else row.get("originalSize")
    return abs(_decimal(raw))


def _post_close_protection_plan(
    before_protection: Mapping[str, List[Dict[str, Any]]],
    before_side: str,
    after_size: Decimal,
) -> List[Dict[str, Any]]:
    """Decide what to do with the protection after a close.

    Returns one instruction per live protection row:

    ``{"action": "remove", ...}``
        the position is GONE - the conditional is an orphan. Bulk does NOT
        auto-remove a reduce-only conditional when the position it protects
        is closed (measured on testnet, 2026-11-29), so it has to be
        cancelled explicitly.

    ``{"action": "resize", ...}``
        the position is SMALLER than the protection covers - the conditional
        would close more than is left, so it must be re-placed at the
        remaining size.

    ``{"action": "keep", ...}``
        the protection already matches the remaining position - leave it
        alone. This is the case for an INTENTIONALLY PARTIAL protection: it
        is never silently increased.

    The protection's trigger price, its type (take profit / stop loss) and
    its trigger direction are all preserved: only the QUANTITY changes.
    """
    plan: List[Dict[str, Any]] = []
    remaining = abs(after_size)
    # The two legs of ONE native range order share its order id: cancelling
    # either leg cancels the whole order, and resizing it means re-placing
    # the whole range. The plan therefore works on the RANGE as a unit and
    # emits ONE instruction for it, so the order id is cancelled EXACTLY
    # ONCE.
    seen_ranges: set[str] = set()
    for bucket in ("tp", "sl"):
        for row in before_protection.get(bucket) or []:
            oid = str(row.get("orderId") or row.get("oid") or "").strip()
            is_range_leg = bool(row.get("is_range_leg"))
            if is_range_leg and oid in seen_ranges:
                # The other leg of a range order already in the plan.
                continue
            covered = _protection_size_of(row)
            instruction: Dict[str, Any] = {
                "bucket": bucket,
                "oid": oid,
                "row": row,
                "covered_size": covered,
                "remaining_size": remaining,
                "is_range_leg": is_range_leg,
            }
            if remaining == 0:
                instruction["action"] = "remove"
            elif covered > remaining:
                instruction["action"] = "resize"
                instruction["new_size"] = remaining
            else:
                instruction["action"] = "keep"
            plan.append(instruction)
            if is_range_leg:
                seen_ranges.add(oid)
    return plan


def _execute_post_close_protection(
    credentials: Mapping[str, str],
    account: str,
    symbol: str,
    isolated: bool,
    plan: List[Dict[str, Any]],
    before_protection: Optional[Mapping[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Carry out a post-close protection plan.

    Every step is best effort and NEVER masks the close outcome: the caller
    reports the position-close result and the protection-management result
    separately.

    A removal is a cancel of the exact order id. A resize is a cancel of the
    old conditional followed by a re-place at the remaining size with the
    SAME trigger price, the SAME type and the SAME trigger direction - and
    the replacement is submitted only after the cancellation is confirmed, so
    a failed cancellation never leaves the position unprotected.
    """
    removed: List[str] = []
    resized: List[str] = []
    kept: List[str] = []
    failures: List[Dict[str, Any]] = []

    for instruction in plan:
        action = str(instruction.get("action") or "")
        oid = str(instruction.get("oid") or "")
        row = instruction.get("row") or {}
        if action == "keep":
            kept.append(oid)
            continue
        if not oid:
            failures.append({"oid": "", "action": action,
                             "reason": "PROTECTION_ORDER_ID_MISSING"})
            continue
        try:
            cancel_response = _submit_order(credentials, [{"cx": {"c": symbol, "oid": oid}}])
        except Exception as exc:  # noqa: BLE001 - outcome may be unknown
            failures.append({"oid": oid, "action": action,
                             "reason": "PROTECTION_CANCEL_UNCERTAIN",
                             "error_type": type(exc).__name__})
            continue
        parsed = _position_action_status(cancel_response)
        if parsed["classification"] == "rejected":
            failures.append({"oid": oid, "action": action,
                             "reason": "PROTECTION_CANCEL_REJECTED",
                             "bulk_reasons": parsed["reasons"]})
            continue
        removed.append(oid)
        if action != "resize":
            continue

        # ---- resize: re-place at the remaining size -------------------
        bucket = str(instruction.get("bucket") or "")
        kind = "tp" if bucket == "tp" else "st"
        new_size = _decimal(instruction.get("new_size") or 0)
        threshold = _conditional_trigger_price(row)
        is_above = _conditional_is_above(row)
        if threshold is None or threshold <= 0 or new_size <= 0 or is_above is None:
            failures.append({"oid": oid, "action": action,
                             "reason": "PROTECTION_RESIZE_UNSUPPORTED"})
            continue

        if instruction.get("is_range_leg"):
            # The resized order is a native RANGE / OCO: the WHOLE range is
            # re-placed, with BOTH trigger prices and the optional limit
            # prices preserved and only the QUANTITY changed.
            range_rows = _range_order_rows_for_oid(
                before_protection, oid)
            levels = _range_levels_from_rows(range_rows)
            if levels is None:
                failures.append({"oid": oid, "action": action,
                                 "reason": "PROTECTION_RESIZE_UNSUPPORTED",
                                 "detail": "the range order's two levels could "
                                           "not be read"})
                continue
            tp_level, sl_level = levels
            is_long = _range_order_is_long(range_rows)
            if is_long is None:
                failures.append({"oid": oid, "action": action,
                                 "reason": "PROTECTION_RESIZE_UNSUPPORTED",
                                 "detail": "the range order's position "
                                           "direction could not be read"})
                continue
            lmin, lmax = _range_limit_prices_from_rows(range_rows)
            replacement = _bulk_range_action(
                symbol=symbol, size=new_size,
                pmin=min(tp_level, sl_level), pmax=max(tp_level, sl_level),
                is_long=is_long, isolated=isolated, lmin=lmin, lmax=lmax,
            )
        else:
            replacement = _bulk_conditional_action(
                kind=kind, symbol=symbol, size=new_size,
                threshold=threshold, trigger_above=is_above, isolated=isolated,
            )
        try:
            place_response = _submit_order(credentials, [replacement])
        except Exception as exc:  # noqa: BLE001
            failures.append({"oid": oid, "action": action,
                             "reason": "PROTECTION_RESIZE_UNCERTAIN",
                             "error_type": type(exc).__name__})
            continue
        place_parsed = _position_action_status(place_response)
        if place_parsed["classification"] == "rejected":
            # The replacement was refused: the old conditional has already
            # been cancelled, so the position is now UNPROTECTED. Put the
            # original protection back - at its ORIGINAL size, which is the
            # best available approximation of what was lost - and report the
            # remaining exposure explicitly.
            if instruction.get("is_range_leg"):
                restored = _restore_range_protection(
                    credentials, [row], symbol, isolated, "long")
            else:
                restored = _restore_protection(
                    credentials, kind, symbol,
                    _decimal(instruction.get("covered_size") or 0),
                    threshold, is_above, isolated)
            failures.append({"oid": oid, "action": action,
                             "reason": "PROTECTION_RESIZE_REJECTED",
                             "bulk_reasons": place_parsed["reasons"],
                             "previous_protection_restored": restored,
                             "position_unprotected": restored is False})
            continue
        resized.append(oid)

    return {
        "removed_order_ids": removed,
        "resized_order_ids": resized,
        "kept_order_ids": kept,
        "failures": failures,
        "ok": not failures,
    }


def _manage_protection_after_close(
    credentials: Mapping[str, str],
    account: str,
    symbol: str,
    isolated: bool,
    position_side: str,
    before_protection: Mapping[str, List[Dict[str, Any]]],
    after_size: Decimal,
    after_account: Mapping[str, Any],
) -> Dict[str, Any]:
    """Tidy up the protection after a CONFIRMED close.

    Called ONLY after the position state is verified: a full close
    (``after_size == 0``) or a partial close (the position is smaller).

    Guards, in order:

    1. **Reversal / new position.** If the lane now holds a position of the
       OPPOSITE side, the old position was closed AND a new one opened in
       the same lane (a reversal, or a concurrent ladder fill). The old
       protection belongs to the old position and must not be resized or
       removed against the new one - so nothing is touched.
    2. **Stale snapshot.** The protection rows are re-read from the post-close
       snapshot and only the orders that are STILL resting are considered;
       an order that is already gone is skipped.
    3. **Orphan removal.** A full close leaves the conditional orphaned:
       Bulk does NOT auto-remove a reduce-only conditional when the position
       it protects is closed (measured on testnet, 2026-11-29). Those are
       cancelled explicitly.
    4. **Partial resize.** After a partial close the protection may cover
       more than is left. It is re-placed at the remaining size with the
       SAME trigger price, the SAME type and the SAME trigger direction.
       A protection that already covers LESS than the remaining size is
       left alone - an intentionally partial protection is never silently
       increased.

    The result is reported SEPARATELY from the close outcome: a failure
    here never changes whether the position was closed.
    """
    base: Dict[str, Any] = {
        "protection_removed_order_ids": [],
        "protection_resized_order_ids": [],
        "protection_kept_order_ids": [],
        "protection_failures": [],
        "protection_status": "not_required",
    }

    plan = _post_close_protection_plan(before_protection, position_side, after_size)
    if not plan:
        return base

    # ---- guard 1: reversal / a new position in the same lane ------------
    # The lane is REVALIDATED against a FRESH read before any protection is
    # touched: the snapshot that came with the close can be stale, and a
    # concurrent ladder fill could have opened a new position in the same
    # lane. If the lane now holds a position of the opposite side, the old
    # protection belongs to the closed position and must NOT be resized or
    # removed against the new one.
    live_side: Optional[str] = None
    try:
        fresh = _live_account(credentials)
        lane_rows = [r for r in (fresh.get("positions") or [])
                     if isinstance(r, dict)
                     and str(r.get("symbol") or "").strip().upper() == symbol.upper()
                     and bool(r.get("iso")) == isolated]
    except Exception:  # noqa: BLE001 - fall back to the close snapshot
        lane_rows = [r for r in (after_account.get("positions") or [])
                     if isinstance(r, dict)
                     and str(r.get("symbol") or "").strip().upper() == symbol.upper()
                     and bool(r.get("iso")) == isolated]
    live_rows = [r for r in lane_rows if _decimal(r.get("size")) != 0]
    if live_rows:
        live_side = "long" if _decimal(live_rows[0].get("size")) > 0 else "short"
    if live_side is not None and live_side != position_side:
        base["protection_status"] = "skipped_reversal"
        base["protection_note"] = (
            f"The {symbol} lane now holds a {live_side} position, so the "
            f"protection of the closed {position_side} position was left "
            f"untouched."
        )
        return base

    # ---- guard 2: only rows that are STILL resting ---------------------
    # The trigger book is the authoritative view; when it cannot be read the
    # post-close snapshot is used instead. Either way the answer is which of
    # the captured orders are STILL resting.
    still_resting = set()
    try:
        current = _protection_rows_for_position(
            credentials, after_account, symbol, isolated, position_side)
        for bucket in ("tp", "sl"):
            for row in current.get(bucket) or []:
                oid = str(row.get("orderId") or row.get("oid") or "").strip()
                if oid:
                    still_resting.add(oid)
    except Exception:  # noqa: BLE001 - fall back to the captured rows
        still_resting = {str(i.get("oid") or "") for i in plan if i.get("oid")}
    if not still_resting:
        # The trigger book yielded nothing usable - fall back to the
        # snapshot the close already read, so a protection that IS resting
        # is never mistaken for one that is gone.
        try:
            for row in _conditional_rows(after_account, symbol):
                oid = str(row.get("orderId") or row.get("oid") or "").strip()
                if oid:
                    still_resting.add(oid)
        except Exception:  # noqa: BLE001
            still_resting = {str(i.get("oid") or "") for i in plan if i.get("oid")}

    live_plan = []
    for instruction in plan:
        oid = str(instruction.get("oid") or "")
        if oid and oid not in still_resting:
            # Already gone (Bulk removed it, or someone else did) - nothing
            # to do and nothing to report as a failure.
            continue
        live_plan.append(instruction)
    if not live_plan:
        base["protection_status"] = "not_required"
        return base

    result = _execute_post_close_protection(
        credentials, account, symbol, isolated, live_plan,
        before_protection=before_protection)
    base["protection_removed_order_ids"] = result["removed_order_ids"]
    base["protection_resized_order_ids"] = result["resized_order_ids"]
    base["protection_kept_order_ids"] = result["kept_order_ids"]
    base["protection_failures"] = result["failures"]
    base["protection_status"] = "ok" if result["ok"] else "failed"
    if not result["ok"]:
        base["protection_note"] = (
            "The position close itself was confirmed, but the protection "
            "cleanup did not complete. The failures are listed separately."
        )
    return base


# The bounded read-only verification window after a close submission.
# Roughly three seconds, in short steps, so a position state that is still
# settling gets a chance to settle without the agent ever waiting long
# enough to matter to the operator.
_CLOSE_VERIFY_DEADLINE_SECONDS = 3.0
_CLOSE_VERIFY_POLL_SECONDS = 0.4
# The maximum number of reads inside the window.
_CLOSE_VERIFY_MAX_READS = 12


def _expected_remaining_size(
    requested: Decimal,
    filled: Decimal,
    position_sign: int,
) -> Decimal:
    """The position size the close should leave behind.

    ``requested`` is the size the close asked for, ``filled`` is the
    quantity the exchange confirmed as executed, and ``position_sign`` is
    the sign of the position that was closed (+1 long, -1 short).

    The expected remainder is the position size MINUS what actually traded,
    with the sign of the original position. A full fill of the whole
    position therefore leaves zero, and a partial fill leaves the rest.
    """
    traded = min(abs(filled), abs(requested))
    if traded <= 0:
        return Decimal("0")
    remainder = abs(requested) - traded
    if remainder <= 0:
        return Decimal("0")
    return remainder * (1 if position_sign >= 0 else -1)


def _verify_close_position(
    credentials: Mapping[str, str],
    account: str,
    symbol: str,
    isolated: bool,
    requested: Decimal,
    filled: Decimal,
    position_sign: int,
    expected_change: bool,
) -> Dict[str, Any]:
    """Verify the outcome of a close with BOUNDED READ-ONLY polling.

    The window is at most ``_CLOSE_VERIFY_DEADLINE_SECONDS`` (about three
    seconds) and only ever READS the account state. No order is ever
    resubmitted - not here, not anywhere.

    The polling is guided by the EXECUTION EVIDENCE, not by snapshot
    stability alone:

    * when the exchange confirmed a fill, the position MUST have changed;
      two consecutive unchanged snapshots do NOT end the polling while that
      is still true, because a stale snapshot is exactly the failure mode
      this window exists to absorb;
    * the polling ends when the live size matches the size the execution
      evidence predicts, or when the window expires.

    Returns the settled size, the number of reads and whether the window
    expired with the position still not matching the expectation.
    """
    expected = _expected_remaining_size(requested, filled, position_sign)
    deadline = time.monotonic() + _CLOSE_VERIFY_DEADLINE_SECONDS
    reads = 0
    last: Optional[Decimal] = None
    settled: Optional[Decimal] = None
    expired = True
    last_snapshot: Optional[Mapping[str, Any]] = None

    while True:
        reads += 1
        try:
            snapshot = _validate_close_snapshot(
                credentials, account, _live_account(credentials))
            rows = _position_rows(snapshot, symbol)
            live = _lane_position_size(rows, isolated)
            last_snapshot = snapshot
        except Exception:  # noqa: BLE001 - a failed read is not fatal
            # A read that fails is NOT evidence of anything. The last good
            # snapshot stays in play; the window simply ends on it.
            live = last
            if live is None:
                # Nothing was ever read successfully - there is nothing to
                # verify against, so stop immediately rather than spin.
                break
            # The last good snapshot is retained in ``last_snapshot`` and is
            # what the caller verifies against.
        if live is not None:
            if not expected_change:
                # Nothing is expected to change (the exchange reported no
                # execution), so the FIRST read settles it. Polling further
                # would only add latency without new information.
                settled = live
                expired = False
                break
            if last is not None and live == last:
                # The position SHOULD have changed and did not. A stale
                # snapshot is the likely cause, so keep reading until the
                # window expires rather than believing it.
                settled = live
                if time.monotonic() >= deadline:
                    expired = True
                    break
            else:
                settled = live
            last = live
            if expected_change and settled is not None:
                if abs(settled - expected) <= Decimal("1e-9"):
                    # The live size matches what the execution evidence
                    # predicts - the answer is known, stop reading.
                    expired = False
                    break
            elif expected_change and settled is not None and expected == 0 and settled == 0:
                # A full close: the position is gone, which is exactly what
                # the execution evidence predicted.
                expired = False
                break
        if time.monotonic() >= deadline or reads >= _CLOSE_VERIFY_MAX_READS:
            expired = True
            break
        time.sleep(_CLOSE_VERIFY_POLL_SECONDS)

    return {
        "size": settled if settled is not None else Decimal("0"),
        "expected": expected,
        "reads": reads,
        "expired": expired,
        "snapshot": last_snapshot,
        "matches_expectation": (
            settled is not None and abs(settled - expected) <= Decimal("1e-9")
        ),
    }


def _close_history_evidence(
    credentials: Mapping[str, str],
    symbol: str,
    order_ids: List[Any],
) -> Dict[str, Any]:
    """Read the authoritative order history for one close.

    The order history is the exchange's own record of what executed. It is
    the tie-breaker when the submission response and the position state
    disagree: a history row with ``status: "filled"`` and a non-zero
    ``executedSize`` proves the close happened, whatever an instantaneous
    position snapshot says.

    READ-ONLY. The rows are matched on the order ids from the submission
    response, on the symbol, and on the reduce-only flag. A ladder or entry
    limit is NOT reduce-only and a conditional is never a close, so neither
    can be mistaken for the close this agent submitted.
    """
    if not order_ids:
        return {"filled_sz": None, "row": None}
    wanted = {str(x) for x in order_ids if x}
    try:
        payload = _account_query(credentials, "orderHistory")
    except Exception:  # noqa: BLE001 - the history is optional evidence
        return {"filled_sz": None, "row": None}
    rows = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        return {"filled_sz": None, "row": None}
    best: Optional[Mapping[str, Any]] = None
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("orderId") or "") not in wanted:
            continue
        if str(row.get("symbol") or "").strip().upper() != symbol.strip().upper():
            continue
        if not bool(row.get("reduceOnly")):
            # A ladder or entry limit is NOT reduce-only, so this already
            # excludes them: only a reduce-only close order can be the
            # close this agent submitted.
            continue
        if str(row.get("orderType") or "").strip().lower() in ("takeprofit", "stop"):
            # A conditional protection order, never a close.
            continue
        executed = _decimal(row.get("executedSize"))
        if executed <= 0:
            continue
        if best is None or executed > _decimal(best.get("executedSize")):
            best = row
    if best is None:
        return {"filled_sz": None, "row": None}
    return {"filled_sz": abs(_decimal(best.get("executedSize"))), "row": best}


def _bulk_position_action(credentials: Mapping[str, str], account: str, operation: str, request: Mapping[str, Any]) -> CanonicalResponse:
    """Close a Bulk position natively; TP/SL are handled by
    :func:`_bulk_protection_action`."""
    if operation != "close_position":
        return make_failure(operation, name, account, "NOT_IMPLEMENTED", f"Bulk {operation} is not implemented.")
    requested = str(request.get("symbol") or "").strip()
    if not requested:
        return make_failure(operation, name, account, "MISSING_SYMBOL", "Symbol is required for position action.")
    try:
        market = _find_market(credentials, requested)
    except Exception:
        return make_failure(operation, name, account, "UNKNOWN_SYMBOL", f"Bulk market {requested!r} was not found.")
    symbol = str(market.get("symbol") or "").strip()
    if not symbol:
        return make_failure(operation, name, account, "UNKNOWN_SYMBOL", "Bulk market row has no symbol.")

    try:
        before_account = _validate_close_snapshot(credentials, account, _live_account(credentials))
    except PermissionError as exc:
        return make_failure(operation, name, account, "ACCOUNT_IDENTITY_INVALID", sanitize_error_message(str(exc)))
    except Exception as exc:  # noqa: BLE001
        return make_failure(operation, name, account, "ACCOUNT_SNAPSHOT_INVALID", sanitize_error_message(str(exc)))
    positions = _position_rows(before_account, symbol)
    if not positions:
        return make_failure(operation, name, account, "POSITION_NOT_FOUND", f"No open Bulk position for {symbol} in account {account!r}.")
    if len(positions) != 1:
        return make_failure(operation, name, account, "AMBIGUOUS_POSITION", f"Multiple open Bulk rows match {symbol}; refusing to choose a lane.")
    position = positions[0]
    size = _decimal(position.get("size"))
    if size == 0:
        return make_failure(operation, name, account, "POSITION_NOT_FOUND", f"No open Bulk position for {symbol} in account {account!r}.")
    if not isinstance(position.get("iso"), bool):
        return make_failure(operation, name, account, "POSITION_ROUTING_UNKNOWN", "Bulk position snapshot omitted its base/isolated routing flag.")
    isolated = position["iso"]
    if isolated and not str(position.get("isoPubkey") or "").strip():
        return make_failure(operation, name, account, "POSITION_ROUTING_UNKNOWN", "Bulk isolated position omitted isoPubkey; refusing to route a close.")

    increment = _decimal(market.get("sizeIncrement", market.get("lotSize")), "0")
    precision_raw = market.get("sizeDecimals")
    if increment <= 0 or precision_raw is None:
        return make_failure(operation, name, account, "MARKET_SIZE_METADATA_MISSING", "Bulk market omitted valid size increment/precision metadata.")
    try:
        precision = int(precision_raw)
    except (ValueError, TypeError):
        return make_failure(operation, name, account, "MARKET_SIZE_METADATA_INVALID", "Bulk market sizeDecimals is invalid.")
    abs_size = abs(size)
    precision_step = Decimal(1).scaleb(-precision)
    if precision < 0 or abs_size % increment != 0 or abs_size % precision_step != 0:
        return make_failure(operation, name, account, "POSITION_SIZE_INVALID", "Live Bulk position size does not conform to market increment/precision.")

    close_side = "buy" if size < 0 else "sell"
    position_side = "long" if size > 0 else "short"
    guard_key = (str(credentials.get("account_pubkey") or ""), symbol.upper(), isolated)
    with _close_guard_lock:
        if guard_key in _close_guard:
            return make_failure(operation, name, account, "CLOSE_OUTCOME_UNKNOWN", "A prior Bulk close for this account/market/lane is unresolved; reconcile state before another submission.", data={"close_status": "unknown", "retry_safe": False})
        pending = _pending_close_orders(
            before_account, symbol, close_side, isolated)
        if pending:
            return make_failure(operation, name, account, "CLOSE_IN_PROGRESS", "A matching Bulk reduce-only order is already open; refusing a duplicate close.", data={"close_status": "pending", "retry_safe": False})
        _close_guard.add(guard_key)

    # The protection that exists BEFORE the close. It is captured now so the
    # post-close step knows which orders belonged to THIS position, in THIS
    # symbol and THIS isolation lane - and so a concurrent ladder fill or a
    # position reversal cannot make it touch a new position's protection.
    #
    # The rows are read from the snapshot that was ALREADY fetched, never
    # from a fresh network query: an extra query here would race the close
    # and would make the close depend on a second read succeeding.
    #
    # Nothing is cancelled here: the protection stays in place until the
    # close is CONFIRMED. A rejected, pending or ambiguous close must leave
    # every existing protection untouched.
    try:
        before_protection = _protection_rows_for_position(
            credentials, before_account, symbol, isolated, position_side)
    except Exception:  # noqa: BLE001 - protection state is optional
        before_protection = {"tp": [], "sl": []}

    # Bulk requires r=true for reduce-only and i routes base vs isolated margin.
    action = {"m": {"c": symbol, "b": close_side == "buy", "sz": float(abs_size), "r": True, "i": isolated}}
    try:
        response = _submit_order(credentials, [action])
    except Exception as exc:  # noqa: BLE001 - submission may have reached Bulk
        try:
            after = _validate_close_snapshot(credentials, account, _live_account(credentials))
            remaining = _lane_position_size(_position_rows(after, symbol), isolated)
        except Exception:
            remaining = size
        signed_remaining = _plain_decimal(remaining)
        if remaining * size > 0 and abs(remaining) < abs(size):
            return make_failure(operation, name, account, "CLOSE_PARTIALLY_FILLED", "Bulk submission outcome is uncertain; the live position was reduced. No automatic retry was made.", data={"close_status": "partially_filled", "verified": True, "requested_size": _plain_decimal(abs_size), "remaining_size": _plain_decimal(abs(remaining)), "remaining_signed_size": signed_remaining, "retry_safe": False, "error_type": type(exc).__name__})
        return make_failure(operation, name, account, "CLOSE_OUTCOME_UNKNOWN", "Bulk submission outcome is uncertain. No automatic retry was made.", data={"close_status": "unknown", "verified": False, "requested_size": _plain_decimal(abs_size), "remaining_signed_size": signed_remaining, "remaining_size": _plain_decimal(abs(remaining)), "retry_safe": False, "error_type": type(exc).__name__})

    parsed = _position_action_status(response)
    classification = parsed["classification"]
    outcome = parsed.get("outcome") or classification
    filled_sz = _decimal(parsed.get("filled_sz") or 0)

    if classification == "rejected":
        # The exchange refused the order: nothing traded, so there is
        # nothing to verify and no reason to spend the verification window.
        with _close_guard_lock:
            _close_guard.discard(guard_key)
        return make_failure(operation, name, account, "CLOSE_REJECTED", "Bulk rejected the reduce-only close order.", data={
            "verified": True, "close_status": "rejected", "retry_safe": False,
            "requested_size": _plain_decimal(abs_size),
            "order_ids": parsed["order_ids"], "bulk_status": classification,
            "bulk_outcome": outcome, "native_statuses": parsed["statuses"],
            "executed_size": _plain_decimal(filled_sz),
            "remaining_size": _plain_decimal(size),
            "remaining_signed_size": _plain_decimal(size),
        })

    # ------------------------------------------------------------------
    # Verify the outcome with BOUNDED READ-ONLY POLLING.
    # ------------------------------------------------------------------
    # The window is driven by the EXECUTION EVIDENCE: when the exchange
    # confirmed a fill the position MUST have changed, so two consecutive
    # unchanged snapshots do not end the polling - a stale snapshot is
    # exactly what this window exists to absorb. Only READS happen here;
    # the close order is NEVER resubmitted.
    position_sign = 1 if size > 0 else -1
    confirmed_fill = filled_sz > 0
    verification = _verify_close_position(
        credentials, account, symbol, isolated,
        requested=abs_size, filled=filled_sz,
        position_sign=position_sign, expected_change=confirmed_fill,
    )
    after_size = verification["size"]
    # The snapshot the verifier already read is reused: one more read would
    # race the settle and would only add latency.
    after_account = verification.get("snapshot")
    if not isinstance(after_account, Mapping):
        try:
            after_account = _validate_close_snapshot(
                credentials, account, _live_account(credentials))
            after_size = _lane_position_size(
                _position_rows(after_account, symbol), isolated)
        except Exception as exc:  # noqa: BLE001
            return make_failure(operation, name, account, "CLOSE_VERIFICATION_UNAVAILABLE", "Bulk returned a response but a valid, account-bound positions snapshot could not verify the result; no retry was made.", data={"close_status": "unknown", "verified": False, "retry_safe": False, "order_ids": parsed["order_ids"], "bulk_status": classification, "verification_error": sanitize_error_message(str(exc))})

    common = {
        "verified": True,
        "requested_size": _plain_decimal(abs_size),
        "remaining_size": _plain_decimal(abs(after_size)),
        "remaining_signed_size": _plain_decimal(after_size),
        "order_ids": parsed["order_ids"],
        "bulk_status": classification,
        "bulk_outcome": outcome,
        "native_statuses": parsed["statuses"],
        "executed_size": _plain_decimal(filled_sz),
        "expected_remaining_size": _plain_decimal(verification["expected"]),
        "verification_reads": verification["reads"],
        "verification_expired": verification["expired"],
        "retry_safe": False,
    }
    reduced = after_size * size > 0 and abs(after_size) < abs(size)
    if reduced:
        # The position is smaller than it was. The protection may still cover
        # the OLD size, which would close more than is left, so it is resized
        # to the remaining size. A protection that already covers less is left
        # alone - an intentionally partial protection is never increased.
        protection = _manage_protection_after_close(
            credentials, account, symbol, isolated, position_side,
            before_protection, after_size, after_account)
        return make_failure(operation, name, account, "CLOSE_PARTIALLY_FILLED", "Bulk close reduced but did not flatten the position; no automatic retry was made.", data={**common, "close_status": "partially_filled", **protection})
    if classification == "filled" and after_size == 0:
        with _close_guard_lock:
            _close_guard.discard(guard_key)
        protection = _manage_protection_after_close(
            credentials, account, symbol, isolated, position_side,
            before_protection, after_size, after_account)
        return make_success(operation, name, account, data={**common, "close_status": "fully_closed", **protection})
    if classification == "cancelled":
        with _close_guard_lock:
            _close_guard.discard(guard_key)
        return make_failure(operation, name, account, "CLOSE_CANCELLED", "Bulk cancelled the close order; the position is not confirmed closed.", data={**common, "close_status": "cancelled"})
    after_close_orders = _pending_close_orders(
        after_account, symbol, close_side, isolated)
    if (classification == "pending" or (classification == "unknown" and _payload_ok(response))) and after_close_orders:
        return make_failure(operation, name, account, "CLOSE_ACCEPTED", "Bulk accepted a pending reduce-only close order; the position is not confirmed closed.", data={**common, "close_status": "pending", "open_order_ids": [str(o.get("orderId") or o.get("oid") or "") for o in after_close_orders]})

    # ------------------------------------------------------------------
    # The response and the position state DISAGREE.
    # ------------------------------------------------------------------
    # The authoritative order history settles it. If the history shows the
    # close order FILLED, the close DID happen, whatever the position
    # snapshot says at this instant. This is the case that produced the
    # production CLOSE_OUTCOME_UNKNOWN on 2026-11-29: the response carried
    # "working" + "filled" (which the old parser collapsed to "unknown")
    # while the position had already gone.
    history = _close_history_evidence(credentials, symbol, parsed.get("order_ids") or [])
    if history.get("filled_sz") is not None and history["filled_sz"] > 0:
        history_filled = _decimal(history["filled_sz"])
        expected = _expected_remaining_size(abs_size, history_filled, position_sign)
        if abs(after_size - expected) <= Decimal("1e-9"):
            with _close_guard_lock:
                _close_guard.discard(guard_key)
            protection = _manage_protection_after_close(
                credentials, account, symbol, isolated, position_side,
                before_protection, after_size, after_account)
            if after_size == 0:
                return make_success(operation, name, account, data={**common, "close_status": "fully_closed", "confirmed_by": "order_history", "history_executed_size": _plain_decimal(history_filled), **protection})
            protection = _manage_protection_after_close(
                credentials, account, symbol, isolated, position_side,
                before_protection, after_size, after_account)
            return make_failure(operation, name, account, "CLOSE_PARTIALLY_FILLED", "Bulk close reduced but did not flatten the position; no automatic retry was made.", data={**common, "close_status": "partially_filled", "confirmed_by": "order_history", "history_executed_size": _plain_decimal(history_filled), **protection})
    return make_failure(operation, name, account, "CLOSE_OUTCOME_UNKNOWN", "Bulk response and verified position state do not establish a completed close; no automatic retry was made.", data={**common, "close_status": "unknown"})


def execute(request: Dict[str, Any]) -> CanonicalResponse:
    operation = str(request.get("operation") or "").strip()
    account = str(request.get("account") or "").strip()
    credentials = _lookup_credentials(account)
    if not credentials:
        return make_failure(
            operation=operation or "",
            exchange=name,
            account=account,
            code="UNKNOWN_ACCOUNT",
            message="Bulk account alias is not configured or has an invalid account public key.",
        )

    try:
        if operation == "balance":
            return _balance(credentials, account)
        if operation == "positions_orders":
            return _positions_orders(credentials, account, operation="positions_orders")
        if operation == "positions_management":
            # Wizard list op — same fullAccount snapshot as positions_orders.
            # Mutation actions (set_tp/set_sl/close_position) are separate ops
            # and remain NOT_IMPLEMENTED until explicitly wired.
            return _positions_orders(credentials, account, operation="positions_management")
        if operation == "list_instruments":
            return _list_instruments(credentials, account)
        if operation == "resolve_instrument":
            return _resolve_instrument(credentials, account, request)
        if operation == "market_price":
            return _market_price(credentials, account, request)
        if operation == "new_order":
            return _new_order(credentials, account, request)
        if operation == "ladder":
            return _ladder(credentials, account, request)
        if operation == "cancel_order_group":
            return _cancel_order_group(credentials, account, request)
        if operation in ("set_tp", "set_sl"):
            return _bulk_protection_action(credentials, account, operation, request)
        if operation in ("close_position",):
            return _bulk_position_action(credentials, account, operation, request)
        return make_failure(
            operation=operation,
            exchange=name,
            account=account,
            code="NOT_IMPLEMENTED",
            message=f"Bulk operation {operation!r} is not implemented.",
        )
    except Exception as exc:  # noqa: BLE001 - canonical envelope boundary
        logger.warning("Bulk %s failed: %s", operation, _redact(exc, credentials))
        return make_failure(
            operation=operation,
            exchange=name,
            account=account,
            code="BULK_REQUEST_FAILED",
            message=_redact(exc, credentials),
        )
