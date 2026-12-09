"""Telegram screens for aggregate Take Profit / Stop Loss management.

Like :mod:`summative_report_ui` this module has **no** Telegram import and no
TradeDesk import.  The wizard supplies the desk and persists the plan on the
report state; this module only renders the screens and manipulates the plan.

The flow is::

    instrument details
      -> Set TP / Set SL / Remove TP / Remove SL
      -> BUY / SELL  (the existing position's direction)
      -> price
      -> all eligible accounts / selected accounts
      -> preview
      -> confirm
      -> (background execution)
      -> verified results
"""

from __future__ import annotations

import logging
from decimal import Decimal
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import summative_protection as protection
from .summative_protection import (
    DIRECTION_LONG,
    DIRECTION_SHORT,
    ELIGIBLE_EXCHANGES,
    EXCLUDED_EXCHANGES,
    NO_PROTECTION_EXCHANGES,
    OP_REMOVE_SL,
    OP_REMOVE_TP,
    OP_SET_SL,
    OP_SET_TP,
    Exclusion,
    ProtectionOutcome,
    ProtectionPlan,
    ProtectionTarget,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProtectionView:
    """A rendered protection screen."""

    text: str
    buttons: List[List[Dict[str, str]]]


#: Callback prefix for the protection flow.  Every protection callback is
#: namespaced so it can never collide with the read-only report callbacks.
PROT_PREFIX = "sr:prot"

#: Key under which the pending plan is stored on ``state.report``.
PLAN_KEY = "protection_plan"

#: Key under which the chosen protection leg is stored ("tp" or "sl").
#: The centralized workflow asks for the leg directly, so the user never has
#: to choose the operation first.
LEG_KEY = "protection_leg"

#: Key under which the pending operation is stored on ``state.report``.
OPERATION_KEY = "protection_operation"

#: Key under which the pending instrument is stored on ``state.report``.
INSTRUMENT_KEY = "protection_instrument"

#: Key under which the selected account keys are stored on ``state.report``.
ACCOUNTS_KEY = "protection_accounts"

#: Key under which the selected direction is stored on ``state.report``.
DIRECTION_KEY = "protection_direction"

#: Key under which the entered price is stored on ``state.report``.
PRICE_KEY = "protection_price"

#: Key under which the job id is stored on ``state.report``.
JOB_KEY = "protection_job_id"


def _b(text: str, callback_data: str) -> Dict[str, str]:
    return {"text": text, "callback_data": callback_data}


def _fmt_price(value: Any) -> str:
    if value is None:
        return "—"
    try:
        d = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return str(value)
    if d >= 1000:
        return f"{d:,.2f}"
    if d >= 1:
        return f"{d:,.4f}".rstrip("0").rstrip(".") or "0"
    return f"{d:,.8f}".rstrip("0").rstrip(".") or "0"


def _fmt_qty(value: Any) -> str:
    if value is None:
        return "—"
    try:
        d = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return str(value)
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def operation_label(operation: str) -> str:
    """Human label for an operation."""
    return {
        OP_SET_TP: "Set Take Profit",
        OP_SET_SL: "Set Stop Loss",
        OP_REMOVE_TP: "Remove Take Profit",
        OP_REMOVE_SL: "Remove Stop Loss",
    }.get(operation, operation)


def leg_label(operation: str) -> str:
    """``TP`` or ``SL`` for the leg an operation touches."""
    return "TP" if protection.operation_leg(operation) == "tp" else "SL"


def other_leg_label(operation: str) -> str:
    """``TP`` or ``SL`` for the leg an operation must preserve."""
    return "TP" if protection.operation_other_leg(operation) == "tp" else "SL"


# ---------------------------------------------------------------------------
# Instrument + candidate collection
# ---------------------------------------------------------------------------


def instrument_positions(state: Any) -> List[Any]:
    """Return the cached report positions for the selected instrument."""
    snapshot = state.report.get("snapshot")
    if snapshot is None:
        return []
    instrument = state.report.get(INSTRUMENT_KEY)
    scoped = snapshot.filtered(
        state.report.get("filter_exchange"), state.report.get("filter_account")
    )
    return [p for p in scoped.positions if p.instrument_key == instrument]


def position_unit(position: Any) -> str:
    """The unit a position's quantity is expressed in.

    MT5 rows are CFD lots and must never be summed with a token quantity.
    """
    unit = getattr(position, "quantity_unit", None)
    if unit:
        return str(unit)
    if getattr(position, "raw_lots", None) is not None:
        return "lots"
    symbol = str(getattr(position, "symbol", "") or "").strip()
    return symbol or "?"


def candidates_for(state: Any, direction: str) -> List[ProtectionTarget]:
    """Build the write candidates for the selected instrument and direction.

    Only positions whose *own* direction matches are returned.  A position
    with the opposite direction is never flipped and never included.
    """
    wanted = protection.normalize_direction(direction)
    out: List[ProtectionTarget] = []
    for position in instrument_positions(state):
        side = protection.normalize_position_side(getattr(position, "side", None))
        if wanted is None or side != wanted:
            continue
        # The native symbol and the side come from the shared helpers, so
        # the plan describes a position exactly the way the fresh read and
        # the verification read do.
        native_symbol = protection.normalize_native_symbol(
            getattr(position, "exchange_instrument", None),
            getattr(position, "symbol", None),
        )
        if not native_symbol:
            continue
        # The symbol the venue's write operation expects.  Venues that map
        # the symbol to their own native market internally accept the
        # display symbol they published; the identity comparison still uses
        # the native symbol above.
        write_symbol = str(getattr(position, "symbol", "") or "").strip() or None
        tickets = getattr(position, "position_tickets", None) or []
        ticket = getattr(position, "ticket", None)
        if ticket in (None, "") and len(tickets) == 1:
            ticket = tickets[0]
        out.append(
            ProtectionTarget(
                exchange=str(getattr(position, "exchange", "") or ""),
                account=str(getattr(position, "account", "") or ""),
                account_label=str(
                    getattr(position, "account_label", "")
                    or getattr(position, "account", "")
                    or ""
                ),
                native_symbol=native_symbol,
                write_symbol=write_symbol,
                instrument_key=str(getattr(position, "instrument_key", "") or ""),
                side=side or "",
                ticket=str(ticket) if ticket not in (None, "") else None,
                tickets=[str(t) for t in tickets] or None,
                size=getattr(position, "size", None),
                unit=position_unit(position),
                entry_price=getattr(position, "entry_price", None),
                mark=getattr(position, "mark", None),
                existing_tp=getattr(position, "tp", None),
                existing_tp_count=getattr(position, "tp_count", None),
                existing_sl=getattr(position, "sl", None),
                existing_sl_count=getattr(position, "sl_count", None),
                reference_price=getattr(position, "mark", None)
                or getattr(position, "entry_price", None),
            )
        )
    return out


def direction_summary(candidates: Sequence[ProtectionTarget]) -> Dict[str, int]:
    """Count the candidates per direction, for the direction screen."""
    counts = {DIRECTION_LONG: 0, DIRECTION_SHORT: 0}
    for target in candidates:
        side = protection.normalize_position_side(target.side)
        if side in counts:
            counts[side] += 1
    return counts


def coverage_incomplete(state: Any) -> List[str]:
    """Accounts whose positions could not be read for this instrument."""
    snapshot = state.report.get("snapshot")
    if snapshot is None:
        return []
    scoped = snapshot.filtered(
        state.report.get("filter_exchange"), state.report.get("filter_account")
    )
    out: List[str] = []
    for account in getattr(scoped, "accounts", []) or []:
        if getattr(account, "positions_ok", False):
            continue
        out.append(
            f"{account.exchange}/{account.account_label or account.account}: "
            "positions unavailable"
        )
    return out


# ---------------------------------------------------------------------------
# Plan construction
# ---------------------------------------------------------------------------


def build_plan(state: Any, desk: Any = None) -> ProtectionPlan:
    """Build the confirmed plan from the stored selection.

    When a desk is supplied the venue's tick size is fetched for every
    target, so each account's price is rounded with *its own* tick.  The
    rounded price is stored on the target and is what the confirmation
    screen shows and what the write uses.
    """
    operation = state.report.get(OPERATION_KEY) or OP_SET_TP
    instrument = state.report.get(INSTRUMENT_KEY) or ""
    direction = state.report.get(DIRECTION_KEY) or DIRECTION_LONG
    raw_price = state.report.get(PRICE_KEY)
    # The stored price is the raw user input (a string).  It must be parsed
    # into a Decimal before the plan builder can round it to the venue tick.
    price = protection.parse_price(raw_price) if raw_price is not None else None
    selected = state.report.get(ACCOUNTS_KEY)

    candidates = candidates_for(state, direction)
    if selected is not None:
        allowed = set(selected)
        candidates = [
            c for c in candidates if f"{c.exchange}/{c.account}" in allowed
        ]
    planner = getattr(desk, "plan_protection", protection.build_plan)
    plan = planner(
        operation=operation,
        instrument_key=instrument,
        direction=direction,
        price=price,
        candidates=candidates,
        eligible_exchanges=list(ELIGIBLE_EXCHANGES),
        coverage_incomplete=coverage_incomplete(state),
    )

    if desk is not None and not plan.is_removal:
        _apply_venue_ticks(desk, plan)
    return plan


def _apply_venue_ticks(desk: Any, plan: ProtectionPlan) -> None:
    """Round every target's price with its own venue tick size.

    A target whose venue cannot report a usable tick is **excluded** from the
    plan rather than written with an unrounded price.  Guessing the grid is
    not safe: a price off the venue's tick can be rejected outright, or worse,
    accepted as a different price than the user confirmed.
    """
    from .summative_protection_exec import fetch_ticks_for_plan, lane_tick_key

    ticks = fetch_ticks_for_plan(desk, plan)
    kept: List[ProtectionTarget] = []
    for target in plan.targets:
        tick = ticks.get(lane_tick_key(target))
        if tick is None:
            plan.exclusions.append(
                protection.Exclusion(
                    exchange=target.exchange,
                    account=target.account,
                    account_label=target.account_label,
                    native_symbol=target.native_symbol,
                    reason=(
                        "venue did not report a tick size, so the price "
                        "cannot be rounded to a valid trigger price"
                    ),
                    identity=target.identity,
                )
            )
            plan.warnings.append(
                f"{target.exchange}/{target.account}: excluded - no tick size "
                f"reported for {_fmt_price(plan.requested_price)}"
            )
            continue
        rounded = protection.round_to_tick(plan.requested_price, tick)
        if not rounded.usable:
            plan.exclusions.append(
                protection.Exclusion(
                    exchange=target.exchange,
                    account=target.account,
                    account_label=target.account_label,
                    native_symbol=target.native_symbol,
                    reason=rounded.error or "price cannot be rounded to the venue tick",
                    identity=target.identity,
                )
            )
            continue
        # Re-validate AFTER rounding: a tick rounding can move the price
        # across the reference price and make the trigger invalid.
        problem = protection.validate_trigger_price(
            operation=plan.operation,
            price=rounded.rounded,
            position_side=target.side,
            reference_price=target.reference_price,
        )
        if problem:
            plan.exclusions.append(
                protection.Exclusion(
                    exchange=target.exchange,
                    account=target.account,
                    account_label=target.account_label,
                    native_symbol=target.native_symbol,
                    reason=f"{problem} (after rounding to the venue tick)",
                    identity=target.identity,
                )
            )
            continue
        target.tick = tick
        target.rounded_price = rounded.rounded
        kept.append(target)
        if rounded.changed:
            plan.warnings.append(
                f"{target.exchange}/{target.account}: price rounded to "
                f"{_fmt_price(rounded.rounded)} (tick {tick})"
            )
    plan.targets = kept


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------


def instrument_direction_entries(state: Any) -> List[Dict[str, Any]]:
    """Every instrument/direction combination that has open positions.

    The list is derived from the cached Summative Report snapshot, so it
    covers every instrument and every exchange/account — never just the top
    few.  Canonical instrument grouping is preserved because the snapshot's
    own ``instrument_key`` is used as the group key.
    """
    snapshot = state.report.get("snapshot")
    if snapshot is None:
        return []
    scoped = snapshot.filtered(
        state.report.get("filter_exchange"), state.report.get("filter_account")
    )
    groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for pos in scoped.positions:
        side = protection.normalize_position_side(getattr(pos, "side", None))
        if side is None:
            continue
        key = (str(getattr(pos, "instrument_key", "") or ""), side)
        entry = groups.get(key)
        if entry is None:
            entry = {
                "instrument_key": key[0],
                "side": side,
                "volume": Decimal("0"),
                "volume_any": False,
                "accounts": set(),
                "positions": 0,
                "native_symbols": set(),
            }
            groups[key] = entry
        entry["positions"] += 1
        size = getattr(pos, "size", None)
        if size is not None:
            entry["volume"] += size
            entry["volume_any"] = True
        entry["accounts"].add(
            (str(getattr(pos, "exchange", "") or ""),
             str(getattr(pos, "account", "") or ""))
        )
        native = str(getattr(pos, "exchange_instrument", "") or "").strip()
        if native:
            entry["native_symbols"].add(native)

    entries = list(groups.values())
    # Long before short, then by instrument: a stable, predictable order.
    entries.sort(
        key=lambda e: (
            0 if e["side"] == DIRECTION_LONG else 1,
            e["instrument_key"].lower(),
        )
    )
    return entries


def _direction_icon(side: str) -> str:
    """Blue for BUY/LONG, red for SELL/SHORT."""
    return "🔵" if side == DIRECTION_LONG else "🔴"


def instrument_menu_screen(state: Any) -> ProtectionView:
    """The per-instrument protection menu.

    The direction is already known — the picker button determined it — so the
    user is never asked again.  The menu offers the two protection legs and
    states the default scope.
    """
    instrument = state.report.get(INSTRUMENT_KEY) or "?"
    direction = state.report.get(DIRECTION_KEY) or DIRECTION_LONG
    candidates = candidates_for(state, direction)
    accounts = {
        f"{t.exchange}/{t.account}" for t in candidates
    }
    lines = [
        f"{_direction_icon(direction)} {instrument} — "
        f"{protection.position_side_label(direction)}",
        "",
        "Scope: All exchanges and accounts",
        f"Accounts with matching positions: {len(accounts)}",
        f"Positions: {len(candidates)}",
        "",
        "Choose the protection to change:",
        "",
        "Both legs can be changed; each change preserves the other.",
    ]
    buttons = [
        [_b("Change TP", f"{PROT_PREFIX}:leg:tp")],
        [_b("Change SL", f"{PROT_PREFIX}:leg:sl")],
        [_b("◀ Back", "sr:a"), _b("🏠 Home", "sr:h")],
    ]
    return ProtectionView("\n".join(lines), buttons)


def leg_price_screen(state: Any) -> ProtectionView:
    """The price prompt for one protection leg.

    The prompt names the instrument and the direction, and says that 0
    removes the protection.
    """
    leg = state.report.get(LEG_KEY) or "tp"
    instrument = state.report.get(INSTRUMENT_KEY) or "?"
    direction = state.report.get(DIRECTION_KEY) or DIRECTION_LONG
    side_text = protection.position_side_label(direction)
    lines = [
        f"🛡 Change {leg.upper()} — {instrument} {side_text}",
        "",
        f"Enter desired {leg.upper()} price for all {instrument} {side_text} "
        "positions across all exchanges and accounts.",
        f"Enter 0 to remove {leg.upper()}.",
        "",
        "The opposite protection leg is preserved on every position.",
    ]
    buttons = [
        [_b("◀ Back", f"{PROT_PREFIX}:back:menu"), _b("🏠 Home", "sr:h"),
         _b("✕ Cancel", f"{PROT_PREFIX}:cancel")],
    ]
    return ProtectionView("\n".join(lines), buttons)


def direction_screen(state: Any) -> ProtectionView:
    """The BUY / SELL screen.

    When every existing position already points the same way, that direction
    is preselected and the screen says so.
    """
    operation = state.report.get(OPERATION_KEY) or OP_SET_TP
    candidates = candidates_for(state, DIRECTION_LONG) + candidates_for(
        state, DIRECTION_SHORT
    )
    counts = direction_summary(candidates)
    lines = [
        f"🛡 {operation_label(operation)}",
        "",
        "Select the direction of the EXISTING positions to modify:",
        "",
        f"• BUY — existing long positions: {counts[DIRECTION_LONG]}",
        f"• SELL — existing short positions: {counts[DIRECTION_SHORT]}",
        "",
    ]
    if counts[DIRECTION_LONG] and not counts[DIRECTION_SHORT]:
        lines.append("→ All existing positions are LONG. BUY is preselected.")
    elif counts[DIRECTION_SHORT] and not counts[DIRECTION_LONG]:
        lines.append("→ All existing positions are SHORT. SELL is preselected.")
    elif not counts[DIRECTION_LONG] and not counts[DIRECTION_SHORT]:
        lines.append("→ No open positions for this instrument.")
    lines += [
        "",
        "Opposite-direction positions are never modified.",
    ]
    buttons = [
        [_b("🟢 BUY (long)", f"{PROT_PREFIX}:dir:{DIRECTION_LONG}")],
        [_b("🔴 SELL (short)", f"{PROT_PREFIX}:dir:{DIRECTION_SHORT}")],
        [_b("◀ Back", "sr:a"), _b("🏠 Home", "sr:h")],
    ]
    return ProtectionView("\n".join(lines), buttons)


def price_screen(state: Any) -> ProtectionView:
    """The price entry screen."""
    operation = state.report.get(OPERATION_KEY) or OP_SET_TP
    direction = state.report.get(DIRECTION_KEY) or DIRECTION_LONG
    instrument = state.report.get(INSTRUMENT_KEY) or "?"
    lines = [
        f"🛡 {operation_label(operation)} — {instrument}",
        "",
        f"Direction: {protection.position_side_label(direction)}",
        "",
    ]
    if protection.is_removal(operation):
        lines += [
            "This removes the protection that is currently set.",
            "The opposite protection is left untouched.",
            "",
            "Continue to preview the accounts that will be affected.",
        ]
    else:
        lines += [
            "Type the absolute price for every selected account.",
            "",
            "The price is rounded to the venue's tick size and validated",
            "against the current market price.",
            "",
            f"The existing {other_leg_label(operation)} is preserved.",
        ]
    buttons = [
        [_b("◀ Back", f"{PROT_PREFIX}:back:dir"),
         _b("🏠 Home", "sr:h"),
         _b("✕ Cancel", f"{PROT_PREFIX}:cancel")],
    ]
    return ProtectionView("\n".join(lines), buttons)


def accounts_screen(state: Any) -> ProtectionView:
    """The account selection screen."""
    operation = state.report.get(OPERATION_KEY) or OP_SET_TP
    direction = state.report.get(DIRECTION_KEY) or DIRECTION_LONG
    instrument = state.report.get(INSTRUMENT_KEY) or "?"
    candidates = candidates_for(state, direction)
    accounts: Dict[str, str] = {}
    for target in candidates:
        key = f"{target.exchange}/{target.account}"
        accounts.setdefault(key, target.account_label or target.account)

    lines = [
        f"🛡 {operation_label(operation)} — {instrument}",
        "",
        f"Direction: {protection.position_side_label(direction)}",
        f"Accounts with matching positions: {len(accounts)}",
        f"Positions: {len(candidates)}",
        "",
        "Choose which accounts to modify:",
    ]
    for key, label in sorted(accounts.items()):
        exchange = key.split("/", 1)[0]
        eligible, reason = protection.exchange_eligibility(exchange)
        mark = "✅" if eligible else "⛔"
        suffix = "" if eligible else f"  ({reason})"
        lines.append(f"{mark} {key} — {label}{suffix}")
    buttons = [[_b("✅ All eligible accounts", f"{PROT_PREFIX}:acct:all")]]
    buttons.append([_b("▶ Preview", f"{PROT_PREFIX}:preview")])
    rows: List[List[Dict[str, str]]] = []
    row: List[Dict[str, str]] = []
    for index, key in enumerate(sorted(accounts)):
        row.append(_b(f"{key.split('/', 1)[0][:6]}", f"{PROT_PREFIX}:acct:{index}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if rows:
        buttons.extend(rows)
    buttons.append([_b("◀ Back", f"{PROT_PREFIX}:back:price"),
                     _b("🏠 Home", "sr:h"),
                     _b("✕ Cancel", f"{PROT_PREFIX}:cancel")])
    return ProtectionView("\n".join(lines), buttons)


def preview_screen(state: Any, desk: Any = None) -> ProtectionView:
    """The preview / confirmation screen.

    Everything the user must see before confirming is on this screen:
    eligible accounts and positions, total quantity per unit, existing
    protection, the requested and rounded prices, and every excluded account
    with its reason.
    """
    plan = build_plan(state, desk)
    state.report[PLAN_KEY] = plan
    operation = plan.operation
    leg = leg_label(operation)
    other = other_leg_label(operation)

    lines = [
        f"🛡 {operation_label(operation)} — {plan.instrument_key}",
        "",
        f"Direction: {protection.position_side_label(plan.direction)}",
        f"Eligible accounts: {plan.account_count}",
        f"Positions to modify: {plan.position_count}",
        "",
    ]

    if plan.is_removal:
        lines += [
            f"Requested: REMOVE the existing {leg}",
            "",
        ]
    else:
        requested = _fmt_price(plan.requested_price)
        rounded = _fmt_price(plan.rounded_price)
        if plan.price_changed:
            lines += [
                f"Requested price: {requested}",
                f"Price after tick rounding: {rounded}"
                + (f"  (tick {plan.tick})" if plan.tick else ""),
                "",
            ]
        else:
            lines += [
                f"Requested price: {requested}",
                "",
            ]
        # Each venue has its own tick size, so the price that will actually
        # be written is shown per account.
        distinct = sorted(
            {
                (t.rounded_price, t.tick)
                for t in plan.targets
                if t.rounded_price is not None
            },
            key=lambda pair: (pair[0] is None, str(pair[0])),
        )
        if len(distinct) > 1:
            lines.append("Price per venue (after tick rounding):")
            for price_value, tick in distinct:
                tick_text = f" (tick {tick})" if tick else ""
                lines.append(f"• {_fmt_price(price_value)}{tick_text}")
            lines.append("")

    totals = plan.quantity_by_unit()
    if totals:
        lines.append("Total quantity:")
        for unit, value in sorted(totals.items()):
            lines.append(f"• {_fmt_qty(value)} {unit}")
        lines.append("")

    lines.append("Accounts and positions:")
    for exchange, account, label in plan.accounts():
        targets = [t for t in plan.targets if t.exchange == exchange and t.account == account]
        lines.append(f"• {exchange}/{label}")
        for target in targets:
            tp = _fmt_price(target.existing_tp) if target.existing_tp else "none"
            sl = _fmt_price(target.existing_sl) if target.existing_sl else "none"
            ticket = f" · ticket {target.ticket}" if target.ticket else ""
            lines.append(
                f"   {_fmt_qty(target.size)} {target.unit} {target.native_symbol}"
                f" {protection.position_side_label(target.side).split(' ')[0]}{ticket}"
            )
            lines.append(f"   existing TP {tp} · existing SL {sl}")
            if not plan.is_removal and target.rounded_price is not None:
                lines.append(f"   new {leg} {_fmt_price(target.rounded_price)}")
    lines.append("")

    lines.append(f"The existing {other} is preserved on every position.")

    if plan.exclusions:
        lines += ["", "Excluded:"]
        for exclusion in plan.exclusions:
            label = exclusion.native_symbol or "—"
            lines.append(f"• {exclusion.exchange}/{exclusion.account}: {label}")
            lines.append(f"   {exclusion.reason}")

    if plan.coverage_incomplete:
        lines += ["", "⚠ Incomplete report coverage (not modified):"]
        for item in plan.coverage_incomplete:
            lines.append(f"• {item}")

    lines += [
        "",
        f"Confirm to apply to {plan.position_count} position(s) across "
        f"{plan.account_count} account(s).",
    ]

    from dataclasses import asdict
    from .confirmation import confirmation_fingerprint
    from .summative_protection_exec import build_request
    register = getattr(desk, "register_preview", None)
    receipts = []
    if callable(register):
        for i, target in enumerate(plan.targets, 1):
            request = build_request(plan, target)
            register(request)
            receipts.append([_b(f"Check child {i} status", "receipt:" + request["operation_id"])])
    state.report[JOB_KEY] = plan.preview_id
    state.report["protection_preview_hash"] = confirmation_fingerprint(asdict(plan))
    buttons = [
        [_b("✅ Confirm", f"{PROT_PREFIX}:confirm:{plan.preview_id}")],
        *receipts,
        [_b("◀ Back", f"{PROT_PREFIX}:back:acct"),
         _b("🏠 Home", "sr:h"),
         _b("✕ Cancel", f"{PROT_PREFIX}:cancel")],
    ]
    return ProtectionView("\n".join(lines), buttons)


def result_screen(
    plan: ProtectionPlan,
    outcomes: Sequence[ProtectionOutcome],
    exclusions: Sequence[Exclusion],
    errors: Sequence[str],
) -> ProtectionView:
    """The verified-results screen.

    Every bucket is reported separately: confirmed, failed, skipped,
    unsupported and uncertain.  Nothing that was not verified is shown as
    confirmed.

    A skipped target is reported ONCE.  It used to appear both as a skipped
    outcome and again in the excluded list, which double-counted every
    position the fresh read could not match.  The excluded list now only
    carries the targets that never became an outcome at all.

    The outcome kinds are distinct:
      ``confirmed``   the protection was written and independently verified
      ``failed``      the venue rejected the write
      ``uncertain``   the write could not be proven
      ``skipped``     the target was deliberately not written (changed,
                     ambiguous, duplicate protection, ...)
      ``identity_mismatch``  the report and the live position describe the
                     position differently - the position was NOT proven
                     closed and was NOT modified
      ``closed``      a successful read proved the position is no longer open
      ``read_failed`` the position could not be read at all - never
                     interpreted as a closure
      ``unsupported`` the venue does not support the operation
    """
    from plugins.trade.summative_protection_exec import ProtectionJobResult

    if not isinstance(outcomes, (list, tuple)):  # pragma: no cover - defensive
        outcomes = list(outcomes or [])
    counts = {bucket: 0 for bucket in protection.OUTCOMES}
    for outcome in outcomes:
        counts[outcome.outcome] = counts.get(outcome.outcome, 0) + 1

    confirmed = counts.get(protection.OUTCOME_CONFIRMED, 0)
    failed = counts.get(protection.OUTCOME_FAILED, 0)
    skipped = counts.get(protection.OUTCOME_SKIPPED, 0)
    unsupported = counts.get(protection.OUTCOME_UNSUPPORTED, 0)
    uncertain = counts.get(protection.OUTCOME_UNCERTAIN, 0)
    mismatch = counts.get(protection.OUTCOME_IDENTITY_MISMATCH, 0)
    closed = counts.get(protection.OUTCOME_CLOSED, 0)
    read_failed = counts.get(protection.OUTCOME_READ_FAILED, 0)

    lines = [
        f"\U0001f6e1 {operation_label(plan.operation)} - {plan.instrument_key}",
        "",
        f"\u2705 Confirmed: {confirmed}",
        f"\u274c Failed: {failed}",
        f"\u23ed Skipped: {skipped}",
        f"\U0001f500 Identity mismatch (not modified): {mismatch}",
        f"\U0001f6aa No longer open: {closed}",
        f"\U0001f4e1 Unreadable position: {read_failed}",
        f"\u26d4 Unsupported: {unsupported}",
        f"\u2753 Uncertain: {uncertain}",
        "",
    ]

    def _section(title: str, bucket: str) -> None:
        rows = [o for o in outcomes if o.outcome == bucket]
        if not rows:
            return
        lines.append(title)
        for outcome in rows:
            ticket = f" \u00b7 {outcome.ticket}" if outcome.ticket else ""
            lines.append(
                f"\u2022 {outcome.exchange}/{outcome.account} "
                f"{outcome.native_symbol}{ticket}"
            )
            if outcome.message:
                lines.append(f"   {outcome.message}")
        lines.append("")

    _section("Confirmed:", protection.OUTCOME_CONFIRMED)
    _section("Failed:", protection.OUTCOME_FAILED)
    _section("Uncertain (state must be reconciled):", protection.OUTCOME_UNCERTAIN)
    _section("Identity mismatch (the position was NOT modified):",
              protection.OUTCOME_IDENTITY_MISMATCH)
    _section("No longer open:", protection.OUTCOME_CLOSED)
    _section("Unreadable position (NOT treated as closed):",
              protection.OUTCOME_READ_FAILED)
    _section("Skipped:", protection.OUTCOME_SKIPPED)
    _section("Unsupported:", protection.OUTCOME_UNSUPPORTED)

    # A target that produced an outcome is already reported above.  Only the
    # exclusions that never became an outcome are listed here, so no target
    # is reported twice.
    reported = {
        (o.exchange, o.account, o.native_symbol) for o in outcomes
    }
    remaining = [
        e for e in exclusions
        if (e.exchange, e.account, e.native_symbol) not in reported
    ]
    if remaining:
        lines.append("Excluded:")
        for exclusion in remaining:
            lines.append(
                f"\u2022 {exclusion.exchange}/{exclusion.account} "
                f"{exclusion.native_symbol or ''} - {exclusion.reason}"
            )
        lines.append("")

    if errors:
        lines.append("Errors:")
        for error in errors:
            lines.append(f"\u2022 {error}")
        lines.append("")

    # The opposite-leg claim is only made when at least one position was
    # actually verified.  Claiming it for zero confirmed positions was
    # false: nothing was verified.
    if confirmed:
        lines.append(
            "Opposite-leg preservation was verified on every confirmed position."
        )
    else:
        lines.append(
            "No opposite-leg verification was performed because no position "
            "was confirmed."
        )

    # State plainly whether anything was changed.
    wrote = confirmed + failed + uncertain
    if wrote == 0:
        lines.append("No positions were modified.")
    elif confirmed == 0:
        lines.append(
            "No modifications confirmed; exchange state may have changed."
        )
    buttons = [[_b("\u25c0 Back to report", "sr:m")]]
    return ProtectionView("\n".join(lines), buttons)
