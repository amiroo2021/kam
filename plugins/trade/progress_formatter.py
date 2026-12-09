"""Shared Telegram progress formatter for exchange ladder placement.

Generalised from ``_aftermath_ladder_progress_text``. Reads the progress
contract (``progress_contract.py``) and renders a fixed‑width display that
works across batch, sequential and terminal agents.

See ``progress_contract.py`` for the payload schema.

BACKWARD COMPATIBILITY: ``_aftermath_ladder_progress_text`` in wizard.py
is left unchanged and will be a thin wrapper around this function once
the wizard is updated. Until then this module lives independently.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional


def _volume_text(value: Any, *, drop_zero: bool = False) -> Optional[str]:
    """Return a displayable volume, or None when it is absent.

    A confirmed volume of zero is not confirmation. Do not print it.
    """
    if value is None or value == "":
        return None
    text = str(value).strip()
    if not text:
        return None
    if drop_zero:
        try:
            if Decimal(text) == 0:
                return None
        except InvalidOperation:
            pass
    return text


def _outcome_label(info: Mapping[str, Any]) -> Optional[str]:
    """Name the terminal result. In-progress frames stay unlabeled."""
    status = str(info.get("status") or "").strip().lower()
    if status in {"", "submitting", "preparing ladder", "building", "waiting for exchange"}:
        return None
    unknown = int(info.get("unknown") or 0)
    unsubmitted = int(info.get("unsubmitted") or 0)
    total = int(info.get("total") or 0)
    accepted = info.get("accepted")
    rejected = info.get("rejected")
    acc = int(accepted) if accepted is not None else None
    rej = int(rejected) if rejected is not None else None
    verified = _volume_text(info.get("confirmed_volume"), drop_zero=True) is not None
    if unknown:
        return "Ambiguous submission"
    if unsubmitted and status != "acknowledged":
        return "Interrupted submission — unsubmitted orders remain"
    if status == "acknowledged" and not verified:
        return None if unsubmitted else "Verification pending"
    if acc == 0 and rej is not None and total and rej == total:
        return "Total rejection"
    if acc and rej:
        return "Partial success"
    if acc is not None and total and acc == total and not unsubmitted:
        return "Complete success"
    if status == "rejected" and acc in (None, 0):
        return "Total rejection"
    if status == "complete" and acc and total and acc < total:
        return "Partial success"
    return None


def ladder_progress_text(payload: Optional[Mapping[str, Any]] = None) -> str:
    """Render a ladder‑progress frame from a contract‑conformant payload."""
    info: Mapping[str, Any] = dict(payload or {})

    placed = int(info.get("placed") or 0)
    total = int(info.get("total") or 0)
    status = str(info.get("status") or "waiting for exchange")
    symbol = str(info.get("symbol") or "BTC")

    # ── submission mode (batch vs sequential vs terminal) ──
    mode = str(info.get("submission_mode") or "").strip().lower()
    batch_mode = mode == "batch"
    seq_mode = mode == "sequential"
    term_mode = mode == "terminal"

    # ── progress bar ──
    percent = min(100, max(0, round(100 * placed / total))) if total else 0
    bar_fill = round(percent / 10)
    lines = [
        f"Placing ladder: {placed}/{total} ({percent}%)",
        f"[{'█' * bar_fill}{'░' * (10 - bar_fill)}]",
    ]

    # ── volume line ──
    confirm_label = str(info.get("confirm_label") or "")
    if confirm_label:
        # Label follows the volume kind actually present: an accepted amount must
        # never be displayed as "Confirmed" (accepted != independently confirmed).
        if _volume_text(info.get("confirmed_volume"), drop_zero=True):
            vol, label = info["confirmed_volume"], confirm_label
        elif _volume_text(info.get("accepted_volume")):
            # Keep an agent-declared label (e.g. MT5 "Posted volume"); only the
            # generic confirmed label is remapped to the accepted kind.
            generic = confirm_label in ("", "Confirmed volume")
            vol, label = info["accepted_volume"], ("Accepted volume" if generic else confirm_label)
        elif info.get("submitted_volume"):
            vol, label = info["submitted_volume"], "Submitted volume"
        else:
            vol, label = None, None
        if vol is not None:
            lines.append(f"{label}: {vol} {symbol}")
    else:
        # Fallback when no confirm_label was supplied (e.g. a raw frame): show the
        # genuine volume that is present, with a label that names its real kind.
        # Never show 0 while a real accepted/submitted volume is in the frame.
        if _volume_text(info.get("confirmed_volume"), drop_zero=True):
            vol, label = info["confirmed_volume"], "Confirmed volume"
        elif _volume_text(info.get("accepted_volume")):
            vol, label = info["accepted_volume"], "Accepted volume"
        elif info.get("submitted_volume"):
            vol, label = info["submitted_volume"], "Submitted volume"
        else:
            vol, label = None, None
        if vol is not None:
            lines.append(f"{label}: {vol} {symbol}")

    # ── target volume (requested quantized) ──
    target_volume = info.get("target_volume") or info.get("quantized_total_volume")
    if not target_volume:
        target_volume = info.get("requested_volume")
    if target_volume:
        lines.append(f"Target volume: {target_volume} {symbol}")

    # ── batch / sequential / current-child display ──
    if batch_mode:
        bno = int(info.get("batch") or 0)
        tbn = int(info.get("total_batches") or 0)
        cs = info.get("child_start")
        ce = info.get("child_end")
        if bno and tbn:
            lines.append(f"Batch: {bno}/{tbn}")
        if cs is not None and ce is not None:
            lines.append(f"Children: {cs}–{ce}")
    elif seq_mode:
        current = info.get("current_child")
        if current is not None:
            lines.append(f"Current order: {current}")
        elif total:
            lines.append(f"Current order: {min(placed + 1, total)}")
    elif not term_mode and total:
        # fallback when mode isn't set: show current child estimate
        lines.append(f"Current child: {min(placed + 1, total)}")

    # ── state counters ──
    # Accepted and rejected are shown only when the agent supplied them.
    # A missing key is not the same as zero, and unknown is never relabelled
    # as rejected.
    if info.get("accepted") is not None:
        lines.append(f"Accepted: {int(info.get('accepted') or 0)}")
    if info.get("rejected") is not None:
        lines.append(f"Rejected: {int(info.get('rejected') or 0)}")
    lines.extend([
        f"Unknown: {int(info.get('unknown') or 0)}",
        f"Failed: {int(info.get('failed') or 0)}",
        f"Unsubmitted: {int(info.get('unsubmitted') or 0)}",
        f"Status: {status}",
    ])

    # ── elapsed ──
    elapsed = int(float(info.get("elapsed_seconds") or 0))
    lines.append(f"Elapsed: {elapsed}s")
    outcome = _outcome_label(info)
    if outcome:
        lines.append(f"Outcome: {outcome}")

    # ── backoff (only when present) ──
    backoff = info.get("backoff_seconds")
    if backoff is not None:
        lines.append(f"Backoff: {backoff}s")

    return "\n".join(lines)


# ── Aftermath backward‑compat alias ──
# Called by the existing wizard when we update it; returns identically
# formatted text for Aftermath payloads (the original _aftermath_ladder_progress_text).
_aftermath_ladder_progress_text = ladder_progress_text