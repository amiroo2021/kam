"""Shared progress event contract for exchange ladder placement.

Exchange agents emit progress via a callback with these keys. The shared
Telegram formatter reads the same contract regardless of which exchange
emitted it — batch exchanges, sequential exchanges, and MT5 terminal agents
all use the same schema, filling only the fields they genuinely produce.

Never fabricate intermediate progress. Fields that an exchange cannot report
must be absent from the emitted dict, never set to zero or a placeholder.

AGENT-DEFINED CAPABILITIES (read by the wizard, not set at runtime):
    AGENT_LADDER_PROGRESS_MODE: "batch" | "sequential" | "terminal" | "none"
    AGENT_LADDER_VERIFY_MODE: "effects" | "accepted" | "ack"

    These are module-level strings. The wizard reads them once at discovery
    time. "batch" agents emit child_start/child_end; "sequential" agents
    emit current_child instead. "terminal" exchanges (MT5) emit only
    genuinely observable status. "none" agents keep the static fallback
    message and never enter the progress pump.

    AGENT_LADDER_VERIFY_MODE drives the volume label: "effects" →
    "Confirmed volume", "accepted" → "Accepted volume", "ack" →
    "Submitted volume". A formatter consumer may optionally use the
    `confirm_label` key in the progress payload instead.

CONTRACT (all keys optional unless noted):

    status: str                          # REQUIRED
        One of: building, gas_preflight, gas_preflight rejected,
        preparing ladder, signing, submitting, submitted, acknowledged,
        verifying, batch verified, partial verification,
        inter-batch waiting, sequential placing, retrying, complete,
        failed.

    placed: int                          # cumulative orders placed (all states)
    total: int                           # total expected orders in the ladder
    confirmed: Optional[int]             # independently verified orders
    accepted: Optional[int]              # exchange-acknowledged orders
    submitted: Optional[int]             # orders sent to the venue
    unknown: int                         # orders whose state the venue cannot resolve
    failed: int                          # orders confirmed as rejected/failed
    unsubmitted: int                     # orders not yet sent

    symbol: str                          # display symbol (e.g. "SOL")
    submission_mode: str                 # "batch", "sequential", or absent
    confirm_label: str                   # override label: "Confirmed volume" vs "Accepted volume" etc.

    # batch-mode only
    batch: Optional[int]                 # 1-based current batch number
    total_batches: Optional[int]         # total number of batches
    child_start: Optional[int]           # 1-based first child index in current batch
    child_end: Optional[int]             # 1-based last child index in current batch

    # sequential-mode only
    current_child: Optional[int]         # 1-based last submitted child

    # volumes (all strings; decimals formatted by the agent)
    confirmed_volume: Optional[str]
    accepted_volume: Optional[str]
    submitted_volume: Optional[str]
    target_volume: Optional[str]         # requested quantized total volume
    requested_volume: Optional[str]      # original un-quantized total volume

    elapsed_seconds: float
    backoff_seconds: Optional[float]     # only when rate-limit backoff applies
    milestone: Optional[bool]            # truthy → flush immediately (no throttle)

SAFETY: Callback exceptions must never interrupt execution or cause duplicate
        submissions. Every emit site wraps the call in try/except and silently
        swallows errors.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

# ── payload builder ---------------------------------------------------------

def progress_payload(
    *,
    status: str,
    placed: int = 0,
    total: int = 0,
    confirmed: Optional[int] = None,
    accepted: Optional[int] = None,
    submitted: Optional[int] = None,
    unknown: int = 0,
    failed: int = 0,
    unsubmitted: int = 0,
    symbol: str = "",
    submission_mode: str = "",
    confirm_label: str = "",
    batch: Optional[int] = None,
    total_batches: Optional[int] = None,
    child_start: Optional[int] = None,
    child_end: Optional[int] = None,
    current_child: Optional[int] = None,
    confirmed_volume: Optional[str] = None,
    accepted_volume: Optional[str] = None,
    submitted_volume: Optional[str] = None,
    target_volume: Optional[str] = None,
    requested_volume: Optional[str] = None,
    elapsed_seconds: float = 0.0,
    backoff_seconds: Optional[float] = None,
    milestone: Optional[bool] = None,
) -> Dict[str, Any]:
    """Return a normalized progress dict with only non-None fields present."""
    out: Dict[str, Any] = {"status": status, "placed": placed, "total": total}
    for name, val in [
        ("confirmed", confirmed),
        ("accepted", accepted),
        ("submitted", submitted),
        ("unknown", unknown),
        ("failed", failed),
        ("unsubmitted", unsubmitted),
        ("symbol", symbol),
        ("submission_mode", submission_mode),
        ("confirm_label", confirm_label),
        ("batch", batch),
        ("total_batches", total_batches),
        ("child_start", child_start),
        ("child_end", child_end),
        ("current_child", current_child),
        ("confirmed_volume", confirmed_volume),
        ("accepted_volume", accepted_volume),
        ("submitted_volume", submitted_volume),
        ("target_volume", target_volume),
        ("requested_volume", requested_volume),
        ("elapsed_seconds", elapsed_seconds),
        ("backoff_seconds", backoff_seconds),
        ("milestone", milestone),
    ]:
        if val is not None:
            out[name] = val
    return out


# ── capability helpers -----------------------------------------------------

_LABEL_BY_MODE: Dict[str, str] = {
    "effects": "Confirmed volume",
    "accepted": "Accepted volume",
    "ack": "Submitted volume",
}

_MODE_DEFAULTS: Dict[str, str] = {
    "effects": "verifying",
    "accepted": "submitting",
    "ack": "submitting",
}


def completion_status(verify_mode: str) -> str:
    """Return a plausible terminal status for a fully placed ladder."""
    return _MODE_DEFAULTS.get(verify_mode, "submitting")


def volume_label(verify_mode: str) -> str:
    """Return the human-readable volume heading for this verification mode."""
    return _LABEL_BY_MODE.get(verify_mode, "Volume")