"""Reya DEX perpetual exchange agent for KAM /trade.

Credentials (``$HERMES_HOME/.env`` / environment):
  ``REYA_<ALIAS>_PUBLIC``  — the account-OWNER wallet address (0x…40 hex)
  ``REYA_<ALIAS>_PRIVATE`` — the signer private key (0x…64 hex)

``PUBLIC`` is the wallet that owns the perp account; ``PRIVATE`` is the signer
authorised for it. Secrets are never logged or returned.

Phase 1: read-only. ``GET /v2/wallet/{address}/accountSummaries`` returns the
perpetual account's margin figures in rUSD and requires NO signature — the
Reya docs state that "Read-only market and wallet queries do not require a
signature". Mutating operations are intentionally not advertised until the
EIP-712 order-entry path is implemented and verified.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..canonical import (
    CanonicalBalance,
    CanonicalPortfolioSummary,
    make_failure,
    make_success,
    normalize_balance,
    sanitize_error_message,
)

logger = logging.getLogger(__name__)

name = "reya"

DEFAULT_API_BASE = "https://api.reya.xyz/v2"
API_TIMEOUT_SECONDS = 20
_USER_AGENT = "Hermes-KAM-ReyaAgent/1.0"

# Reya's collateral unit for perp margin figures.
_COLLATERAL_UNIT = "rUSD"

_ALIAS_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ADDRESS_PATTERN = re.compile(r"^0x[a-fA-F0-9]{40}$")

# Keep discovery narrow: the live .env holds unrelated REYA_* helper keys.
_PUBLIC_ALIASES = ("PUBLIC", "WALLET", "ADDRESS", "OWNER")
_PRIVATE_ALIASES = ("PRIVATE", "PRIVATE_KEY", "SIGNER_KEY")
_BASE_ALIASES = ("API_BASE", "BASE_URL")


def _hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def _load_dotenv_values(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        try:
            text = path.read_text(encoding="latin-1")
        except OSError:
            return {}
    values: Dict[str, str] = {}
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


def _combined_reya_env() -> Dict[str, Tuple[str, str, str]]:
    out: Dict[str, Tuple[str, str, str]] = {}
    for key, value in os.environ.items():
        if key.upper().startswith("REYA_"):
            out.setdefault(key.upper(), (key, str(value), "env"))
    for key, value in _load_dotenv_values(_hermes_home() / ".env").items():
        if key.upper().startswith("REYA_"):
            out.setdefault(key.upper(), (key, str(value), "dotenv"))
    return out


def _parse_alias_and_suffix(upper_key: str) -> Optional[Tuple[str, str]]:
    if not upper_key.startswith("REYA_"):
        return None
    rest = upper_key[len("REYA_") :]
    known = sorted(set(_PUBLIC_ALIASES + _PRIVATE_ALIASES + _BASE_ALIASES), key=len, reverse=True)
    for suffix in known:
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
    for upper_key, (_actual, value, _src) in _combined_reya_env().items():
        parsed = _parse_alias_and_suffix(upper_key)
        if parsed is None:
            continue
        alias_upper, suffix = parsed
        alias = alias_upper.lower()
        slot = buckets.setdefault(alias, {})
        val = value.strip()
        if suffix in _PUBLIC_ALIASES:
            slot.setdefault("wallet", val)
        elif suffix in _PRIVATE_ALIASES:
            slot.setdefault("private_key", val)
        elif suffix in _BASE_ALIASES:
            slot.setdefault("api_base", val.rstrip("/"))

    env_map = {key: value for key, (_actual, value, _src) in _combined_reya_env().items()}
    global_base = (env_map.get("REYA_API_BASE") or env_map.get("REYA_BASE_URL") or "").strip().rstrip("/")

    complete: Dict[str, Dict[str, str]] = {}
    for alias, fields in buckets.items():
        wallet = str(fields.get("wallet") or "").strip()
        private_key = str(fields.get("private_key") or "").strip()
        if not wallet or not private_key:
            continue
        # Validate the shapes before any request is ever attempted.
        if not _ADDRESS_PATTERN.match(wallet):
            logger.warning("reya: account %s has a malformed wallet address; skipping", alias)
            continue
        if not (private_key.startswith("0x") and len(private_key) == 66):
            logger.warning("reya: account %s has a malformed private key; skipping", alias)
            continue
        if not fields.get("api_base") and global_base:
            fields["api_base"] = global_base
        complete[alias] = fields
    return complete


def list_accounts() -> List[str]:
    return sorted(_discover_credential_map().keys())


def capabilities() -> List[str]:
    return ["balance"]


def _lookup_credentials(account: str) -> Optional[Dict[str, str]]:
    alias = str(account or "").strip().lower()
    if not alias:
        return None
    fields = _discover_credential_map().get(alias)
    if not fields:
        return None
    return {
        "account": alias,
        "wallet": str(fields.get("wallet") or "").strip(),
        "private_key": str(fields.get("private_key") or "").strip(),
        "api_base": str(fields.get("api_base") or DEFAULT_API_BASE).rstrip("/"),
    }


def _redact(text: Any, credentials: Optional[Mapping[str, str]] = None) -> str:
    rendered = str(text or "")
    if credentials:
        for key in ("private_key", "wallet"):
            value = str(credentials.get(key) or "").strip()
            if len(value) >= 6:
                rendered = rendered.replace(value, "***")
    return rendered


def _get_json(credentials: Mapping[str, str], path: str, params: Optional[Mapping[str, Any]] = None) -> Any:
    base = str(credentials.get("api_base") or DEFAULT_API_BASE).rstrip("/")
    query = {k: v for k, v in dict(params or {}).items() if v is not None}
    url = f"{base}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT_SECONDS) as resp:  # noqa: S310 HTTPS API
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                parsed.setdefault("http_status", exc.code)
                return parsed
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"HTTP {exc.code} on Reya {path}: {exc.reason}") from exc
    return json.loads(body)


def _decimal_or_zero(value: Any) -> Decimal:
    try:
        return Decimal(str(value if value is not None else "0"))
    except Exception:  # noqa: BLE001
        return Decimal("0")


def _account_summaries(credentials: Mapping[str, str]) -> List[Dict[str, Any]]:
    """Perp account margin figures. Read-only — no signature required."""
    wallet = str(credentials.get("wallet") or "").strip()
    payload = _get_json(credentials, f"/wallet/{wallet}/accountSummaries")
    if isinstance(payload, dict):
        # The API returns a bare array on success and a RequestError object on
        # failure. A dict here is an error body.
        return []
    if not isinstance(payload, list):
        return []
    return [row for row in payload if isinstance(row, dict)]


def _wallet_accounts(credentials: Mapping[str, str]) -> List[Dict[str, Any]]:
    """All accounts (MAINPERP / SPOT) owned by the wallet."""
    wallet = str(credentials.get("wallet") or "").strip()
    payload = _get_json(credentials, f"/wallet/{wallet}/accounts")
    if not isinstance(payload, list):
        return []
    return [row for row in payload if isinstance(row, dict)]


def _select_perp_summary(
    summaries: List[Dict[str, Any]],
    accounts: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Pick the perpetual account's summary.

    A wallet can own both a MAINPERP and a SPOT account. Prefer the summary
    whose accountId matches a MAINPERP account; fall back to the first
    summary when the wallet exposes no account-type listing.
    """
    if not summaries:
        return None
    perp_ids = {
        str(row.get("accountId"))
        for row in accounts
        if str(row.get("type") or "").upper().startswith("MAINPERP")
    }
    if perp_ids:
        for row in summaries:
            if str(row.get("accountId")) in perp_ids:
                return row
    return summaries[0]


def _handle_balance(account: str):
    operation = "balance"
    credentials = _lookup_credentials(account)
    if credentials is None:
        return make_failure(
            operation, name, str(account or ""), "MISSING_CREDENTIALS",
            "Reya account credentials are not configured.",
        )
    try:
        summaries = _account_summaries(credentials)
        if not summaries:
            return make_failure(
                operation, name, account, "REYA_NO_ACCOUNTS",
                "Reya returned no perpetual account for this wallet.",
            )
        # A wallet can own a MAINPERP and a SPOT account — select the perp one
        # explicitly rather than relying on the array order.
        accounts = _wallet_accounts(credentials)
        summary = _select_perp_summary(summaries, accounts)
        if summary is None:
            return make_failure(
                operation, name, account, "REYA_NO_ACCOUNTS",
                "Reya returned no perpetual account for this wallet.",
            )
        account_id = str(summary.get("accountId") or "")
        collateral = _decimal_or_zero(summary.get("collateralValue"))
        unrealized = _decimal_or_zero(summary.get("unrealizedPnl"))
        margin_balance = _decimal_or_zero(summary.get("marginBalance"))
        equity = _decimal_or_zero(summary.get("equity"))
        free_collateral = _decimal_or_zero(summary.get("freeCollateral"))
        initial_margin = _decimal_or_zero(summary.get("initialMarginRequirement"))
        liquidation_margin = _decimal_or_zero(summary.get("liquidationMarginRequirement"))

        # Balance = the account's collateral value (realized balance after
        # haircuts). marginBalance adds unrealized PnL and is the account value
        # available to cover margin.
        balance: CanonicalBalance = normalize_balance(collateral, _COLLATERAL_UNIT)
        summary_obj = CanonicalPortfolioSummary(
            account_value=normalize_balance(margin_balance, _COLLATERAL_UNIT).value,
            withdrawable=normalize_balance(free_collateral, _COLLATERAL_UNIT).value,
            margin_used=normalize_balance(initial_margin, _COLLATERAL_UNIT).value,
            total_position_value=normalize_balance(unrealized, _COLLATERAL_UNIT).value,
            unit=_COLLATERAL_UNIT,
        )
        return make_success(
            operation,
            name,
            account,
            balance=balance,
            portfolio_summary=summary_obj,
            data={
                "accountId": account_id,
                "collateralValue": str(collateral),
                "marginBalance": str(margin_balance),
                "equity": str(equity),
                "freeCollateral": str(free_collateral),
                "initialMarginRequirement": str(initial_margin),
                "liquidationMarginRequirement": str(liquidation_margin),
                "unrealizedPnl": str(unrealized),
                "updatedAt": summary.get("updatedAt"),
                "pricesUpdatedAt": summary.get("pricesUpdatedAt"),
                "accounts": [
                    {
                        "accountId": str(row.get("accountId") or ""),
                        "collateralValue": str(row.get("collateralValue") or "0"),
                        "marginBalance": str(row.get("marginBalance") or "0"),
                        "freeCollateral": str(row.get("freeCollateral") or "0"),
                    }
                    for row in summaries
                ],
            },
        )
    except Exception as exc:  # noqa: BLE001
        return make_failure(
            operation,
            name,
            account,
            "REYA_BALANCE_ERROR",
            sanitize_error_message(_redact(str(exc), credentials)),
        )


def execute(request: Mapping[str, Any]):
    operation = str(request.get("operation") or "").strip().lower()
    account = str(request.get("account") or "").strip()
    if operation == "balance":
        return _handle_balance(account)
    return make_failure(
        operation or "unknown", name, account, "NOT_IMPLEMENTED",
        f"Reya does not implement {operation!r}.",
    )
