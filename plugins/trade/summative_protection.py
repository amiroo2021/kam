"""Aggregate Take Profit / Stop Loss management for the /trade Summative Report.

This module owns the *logic* of setting or removing a protection leg across
many accounts at once.  It deliberately owns no signing, no execution and no
Telegram transport: the actual write goes through the exchange agent's
existing ``set_tp`` / ``set_sl`` canonical operation, so there is exactly one
implementation of the venue semantics.

Safety rules enforced here
---------------------------
1.  **The opposite leg is never dropped.**  A venue is only allowed into the
    eligible set once its ``set_tp`` / ``set_sl`` path has been audited to
    preserve the *other* protection leg (see :data:`ELIGIBLE_EXCHANGES`).
    Agents that cancel both legs and re-attach them (or that never cancel the
    same-kind order and would stack duplicates) are excluded outright.
2.  **Direction is the position's own direction.**  ``BUY`` means "existing
    long positions", ``SELL`` means "existing short positions".  A position
    whose direction does not match is *excluded*, never flipped.  Agents
    resolve the position themselves from the live snapshot, so the request
    ``side`` is only ever a disambiguation hint.
3.  **Native identifiers only.**  A write targets
    ``(exchange, account, native symbol, side, ticket)``.  The aggregated
    instrument key is used to *select* positions, never to write them.
4.  **Re-read before the write.**  The confirmed plan is compared against a
    fresh position read immediately before execution.  Any position whose
    identity, direction, size or protection state changed is skipped.
5.  **Never include a position that was not in the confirmed plan**, even if
    it opened in the meantime.
6.  **Failures are never reported as successes.**  Outcomes are bucketed into
    confirmed / failed / skipped / unsupported / uncertain, and an account
    whose verification read failed is *uncertain*, never confirmed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------

#: Exchanges whose ``set_tp`` / ``set_sl`` path has been audited to preserve
#: the opposite protection leg.  Everything else is excluded and surfaced to
#: the user with a reason instead of being silently dropped.
ELIGIBLE_EXCHANGES: Dict[str, str] = {
    "apex": "cancels the same-kind position TP/SL only, then re-places",
    "arcus": "cancels the same-kind position TPSL class only, then re-places",
    "azverse": "updates the same-kind profit/stop entrust only",
    "bulk": "scoped protection plan; the other leg survives the OCO rebuild",
    "hibachi": "cancels the same-kind trigger order only, then re-places",
    "hyperliquid": "modifies the target order id only; the sibling oid is untouched",
    "lighter": "cancels the same-kind trigger order only, then re-places",
    "mexc": "re-reads both legs and re-submits both, so neither is lost",
    "mt5": "native modify_position(ticket, tp=) changes one field only",
    "nado": "cancels only the requested trigger kind, then re-places",
    "pacifica": "cancels the TP/SL child only and deliberately omits the other leg",
    "perpl": "cancels the same-kind trigger oids only, then re-places",
    "raydium": "re-reads both legs and re-submits both, so neither is lost",
    "reya": "cancels the same-kind trigger order ids only, then re-places",
    "rise": "cancels the same-kind tpsl order id only, then re-places",
}

#: Exchanges that advertise a protection operation but are excluded, with the
#: reason shown to the user.  Exclusion is explicit — never silent.
EXCLUDED_EXCHANGES: Dict[str, str] = {
    "aftermath": (
        "native SL/TP ticket carries both legs; the opposite-leg merge "
        "semantics are not proven"
    ),
    "ondoperps": (
        "native trigger replacement is not proven to preserve the opposite leg"
    ),
    "qfex": (
        "removal is not implemented and the set path does not cancel the "
        "existing same-kind order (would stack duplicates)"
    ),
    "edgex": (
        "the set path does not cancel the existing same-kind order "
        "(would stack duplicates)"
    ),
    "phemex": (
        "cancels both legs and re-attaches via a min-size bump+reduce, "
        "leaving an unprotected window"
    ),
}

#: Exchanges that cannot set protection at all.
NO_PROTECTION_EXCHANGES: Dict[str, str] = {
    "aster": "venue exposes no positions/protection operations",
    "binance": "venue exposes no positions/protection operations",
    "vestmarkets": "venue has no set_tp / set_sl operation",
    "weex": "balance-only agent",
}

#: Exchanges that must be driven strictly one request at a time.
#: MT5 shares a single bridge session per process and a non-blocking lock, so
#: a concurrent request would fail with MT5_BUSY instead of queueing.
SERIALIZED_EXCHANGES = frozenset({"mt5"})

#: Venues whose aggregate protection operations must not overlap.
#:
#: Nado is in this set because a single aggregate protection job on Nado
#: produces a burst of requests from ONE IP address against a venue whose
#: documented query budget is per IP (2400 weight/minute, 400 weight every
#: 10 seconds).  Nado also keeps the gateway and the trigger service on
#: separate hosts, and a job that overlaps them spends from both budgets
#: at once.  The venue's own limiter paces the individual requests; this
#: set keeps the *operations* of one venue from overlapping so the
#: request burst is shaped rather than merely throttled after the fact.
#:
#: Concurrency BETWEEN independent venues is unaffected: apex, bulk,
#: pacifica and rise still run concurrently with each other and with
#: Nado.
SERIALIZED_VENUE_OPERATIONS = frozenset({"mt5", "nado"})

#: Seconds to wait between two consecutive aggregate protection
#: operations on the SAME venue.  Zero means "no extra pause"; the value
#: is a safety margin on top of the venue's own request pacing, so a
#: burst of operations cannot outrun the documented window.
DEFAULT_VENUE_OPERATION_PAUSE_S: Dict[str, float] = {
    "nado": 0.5,
}

#: The maximum number of accounts of one venue that may be inside the
#: write phase at the same time.  Venues absent from this map use
#: ``DEFAULT_MAX_CONCURRENCY``.
DEFAULT_VENUE_CONCURRENCY: Dict[str, int] = {
    "nado": 1,
}

#: The four supported operations.
OP_SET_TP = "set_tp"
OP_SET_SL = "set_sl"
OP_REMOVE_TP = "remove_tp"
OP_REMOVE_SL = "remove_sl"

OPERATIONS = (OP_SET_TP, OP_SET_SL, OP_REMOVE_TP, OP_REMOVE_SL)

#: ``remove_*`` maps onto the agent operation with a price of zero, which is
#: the universal "remove this leg" contract across the eligible agents.
_REMOVE_TO_AGENT_OP = {OP_REMOVE_TP: OP_SET_TP, OP_REMOVE_SL: OP_SET_SL}

#: The leg an operation touches.
_OP_LEG = {
    OP_SET_TP: "tp",
    OP_SET_SL: "sl",
    OP_REMOVE_TP: "tp",
    OP_REMOVE_SL: "sl",
}

#: The leg an operation must preserve.
_OP_OTHER_LEG = {OP_SET_TP: "sl", OP_SET_SL: "tp", OP_REMOVE_TP: "sl", OP_REMOVE_SL: "tp"}


def agent_operation(operation: str) -> str:
    """Return the canonical agent operation backing ``operation``."""
    return _REMOVE_TO_AGENT_OP.get(operation, operation)


def operation_leg(operation: str) -> str:
    """Return ``"tp"`` or ``"sl"`` — the leg the operation touches."""
    return _OP_LEG[operation]


def operation_other_leg(operation: str) -> str:
    """Return the leg the operation must preserve."""
    return _OP_OTHER_LEG[operation]


def other_leg_of(leg: str) -> str:
    """Return the opposite leg.

    ``other_leg_of("tp")`` is ``"sl"`` and vice versa.  This is the leg-level
    counterpart of :func:`operation_other_leg`.
    """
    return "sl" if str(leg or "").strip().lower() == "tp" else "tp"


def is_removal(operation: str) -> bool:
    """True when the operation removes a leg instead of setting one."""
    return operation in (OP_REMOVE_TP, OP_REMOVE_SL)


def exchange_eligibility(exchange: str) -> Tuple[bool, str]:
    """Return ``(eligible, reason)`` for ``exchange``.

    ``eligible`` is False with a human-readable reason for every excluded
    exchange, so the caller can always explain itself.
    """
    key = str(exchange or "").strip().lower()
    if key in ELIGIBLE_EXCHANGES:
        return True, ELIGIBLE_EXCHANGES[key]
    if key in EXCLUDED_EXCHANGES:
        return False, EXCLUDED_EXCHANGES[key]
    if key in NO_PROTECTION_EXCHANGES:
        return False, NO_PROTECTION_EXCHANGES[key]
    return False, "exchange does not advertise a verified protection operation"


# ---------------------------------------------------------------------------
# Direction
# ---------------------------------------------------------------------------

#: ``BUY`` selects existing LONG positions, ``SELL`` selects existing SHORT
#: positions.  This is the *position* direction, never the closing/trigger
#: direction — the agents derive the closing side themselves.
DIRECTION_LONG = "buy"
DIRECTION_SHORT = "sell"
DIRECTIONS = (DIRECTION_LONG, DIRECTION_SHORT)


def normalize_direction(value: Any) -> Optional[str]:
    """Map ``buy``/``long``/``sell``/``short`` to the canonical direction.

    Returns ``None`` for anything that is not a direction, so a caller can
    refuse rather than guess.
    """
    text = str(value or "").strip().lower()
    if text in {"buy", "long", "b"}:
        return DIRECTION_LONG
    if text in {"sell", "short", "s"}:
        return DIRECTION_SHORT
    return None


def normalize_position_side(value: Any) -> Optional[str]:
    """Map a position's own side onto ``buy`` (long) / ``sell`` (short)."""
    text = str(value or "").strip().lower()
    if text in {"long", "buy", "b", "long_buy"}:
        return DIRECTION_LONG
    if text in {"short", "sell", "s", "long_sell"}:
        return DIRECTION_SHORT
    return None


# ------------------------------------------------------------------
# Shared position identity
# ------------------------------------------------------------------
#
# A position is identified by (exchange, account, native symbol, side,
# ticket).  The SAME position must be described the SAME way by every
# producer: the report snapshot, the confirmed plan, the fresh read and
# the post-write verification.  When two producers disagree about the
# symbol or the side, the identity comparison silently fails and every
# target is reported as "position no longer exists" even though the
# position is still open.
#
# Two conventions exist in the codebase and both are normalized here:
#
#   * symbol  — the venue's native instrument (``exchange_instrument``)
#                when the venue reports one, otherwise the display symbol.
#   * side    — ``buy``/``sell``, with ``long``/``short`` and any casing
#                collapsed onto them.


def normalize_native_symbol(
    exchange_instrument: Any = None,
    symbol: Any = None,
) -> str:
    """The venue-native symbol for a position.

    ``exchange_instrument`` is authoritative when present because it is the
    identifier the venue itself uses for the market.  ``symbol`` is the
    fallback for venues that do not report a separate native instrument.

    The comparison is EXACT: no alias table, no prefix matching and no
    case-folding of the venue's own identifier beyond stripping surrounding
    whitespace.  Two different native symbols are two different markets.
    """
    native = str(exchange_instrument or "").strip()
    if native:
        return native
    return str(symbol or "").strip()


def normalize_identity_side(value: Any) -> str:
    """The canonical side of a position: ``buy`` or ``sell``.

    ``long``/``short``/``buy``/``sell`` in any casing collapse onto
    ``buy``/``sell``.  An unknown side is returned lower-cased and
    unchanged, so it can never accidentally compare equal to a known one.
    """
    normalized = normalize_position_side(value)
    if normalized is not None:
        return normalized
    return str(value or "").strip().lower()


def position_identity_key(
    exchange: Any,
    account: Any,
    exchange_instrument: Any = None,
    symbol: Any = None,
    side: Any = None,
    ticket: Any = None,
) -> str:
    """The exact identity key of one position.

    This is the single definition used by candidate construction, plan
    construction, fresh-position validation, execution target resolution
    and post-write verification.  Two producers describe the same position
    if and only if this key is equal.
    """
    return "|".join(
        (
            str(exchange or "").strip(),
            str(account or "").strip(),
            normalize_native_symbol(exchange_instrument, symbol),
            normalize_identity_side(side),
            str(ticket or "").strip(),
        )
    )


def direction_matches(direction: str, position_side: Any) -> bool:
    """True when ``position_side`` is the direction the user asked for."""
    wanted = normalize_direction(direction)
    actual = normalize_position_side(position_side)
    if wanted is None or actual is None:
        return False
    return wanted == actual


def position_side_label(direction: str) -> str:
    """Human label for the *position* direction."""
    return "Long (BUY)" if normalize_direction(direction) == DIRECTION_LONG else "Short (SELL)"


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


@dataclass
class RoundedPrice:
    """A price after tick rounding, with the reason it may be unusable."""

    requested: Optional[Decimal]
    rounded: Optional[Decimal]
    tick: Optional[Decimal]
    changed: bool = False
    error: Optional[str] = None

    @property
    def usable(self) -> bool:
        return self.error is None and self.rounded is not None


def parse_price(value: Any) -> Optional[Decimal]:
    """Parse a user-entered price.  Returns ``None`` when not numeric."""
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if text == "":
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError, TypeError):
        return None


def round_to_tick(price: Any, tick: Any) -> RoundedPrice:
    """Round ``price`` to the nearest multiple of ``tick``.

    Exact decimal arithmetic throughout: no float ever touches the price.
    A missing or non-positive tick yields an unusable result so the caller
    can EXCLUDE the target rather than write an unrounded price.
    """
    requested = parse_price(price)
    if requested is None:
        return RoundedPrice(None, None, None, error="price is not a number")
    if requested < 0:
        return RoundedPrice(requested, None, None, error="price must not be negative")
    tick_value = parse_price(tick)
    if tick_value is None or tick_value <= 0:
        return RoundedPrice(
            requested, None, None, error="venue did not report a usable tick size"
        )
    # Nearest multiple, ties away from zero (ROUND_HALF_UP semantics).
    steps = (requested / tick_value).quantize(Decimal("1"))
    rounded = (steps * tick_value).quantize(tick_value)
    return RoundedPrice(requested, rounded, tick_value, changed=rounded != requested)


def validate_trigger_price(
    *,
    operation: str,
    price: Decimal,
    position_side: str,
    reference_price: Optional[Decimal],
) -> Optional[str]:
    """Validate a protection price against the venue's trigger direction.

    A take profit must sit on the profitable side of the reference price and a
    stop loss on the losing side.  ``reference_price`` is the mark/entry the
    venue itself reported; without one the check is skipped rather than
    guessed.
    """
    if reference_price is None or reference_price <= 0:
        return None
    side = normalize_position_side(position_side)
    if side is None:
        return None
    leg = operation_leg(operation)
    if leg == "tp":
        if side == DIRECTION_LONG and price <= reference_price:
            return "take profit must be above the current price for a long position"
        if side == DIRECTION_SHORT and price >= reference_price:
            return "take profit must be below the current price for a short position"
    else:
        if side == DIRECTION_LONG and price >= reference_price:
            return "stop loss must be below the current price for a long position"
        if side == DIRECTION_SHORT and price <= reference_price:
            return "stop loss must be above the current price for a short position"
    return None


# ---------------------------------------------------------------------------
# Targets and the plan
# ---------------------------------------------------------------------------


@dataclass
class ProtectionTarget:
    """One position that a protection write will address.

    Identity is ``(exchange, account, native symbol, side, ticket)``.  The
    aggregated instrument key is carried for display only.
    """

    exchange: str
    account: str
    account_label: str = ""
    native_symbol: str = ""
    instrument_key: str = ""
    side: str = ""
    ticket: Optional[str] = None
    tickets: Optional[List[str]] = None
    size: Optional[Decimal] = None
    unit: str = ""
    entry_price: Optional[Decimal] = None
    mark: Optional[Decimal] = None
    existing_tp: Optional[Decimal] = None
    existing_tp_count: Optional[int] = None
    existing_sl: Optional[Decimal] = None
    existing_sl_count: Optional[int] = None
    tick: Optional[Decimal] = None
    reference_price: Optional[Decimal] = None
    #: The price this target will actually receive, after tick rounding for
    #: *this* venue's tick size.  ``None`` means "use the plan price".
    rounded_price: Optional[Decimal] = None
    #: The symbol the venue's ``set_tp``/``set_sl`` operation expects.
    #: This is NOT always the same as ``native_symbol``: the native symbol
    #: identifies the market for the identity comparison, while the write
    #: symbol is what the venue's own handler parses.  Venues that map the
    #: symbol internally accept either; venues that do not need the exact
    #: one they published.  ``None`` means "use native_symbol".
    write_symbol: Optional[str] = None

    @property
    def identity(self) -> str:
        """The exact write key.  Never the aggregated instrument.

        The ticket is included when the venue reported one, so two positions
        of the same symbol and side on different tickets never collide.  When
        no ticket is available the key falls back to the
        exchange/account/symbol/side tuple, which is exactly as precise as
        the venue's own position lookup.

        The symbol and side are normalized by the shared helpers so that the
        report, the plan, the fresh read and the verification read all
        produce the SAME key for the SAME position.
        """
        return position_identity_key(
            self.exchange,
            self.account,
            exchange_instrument=self.native_symbol,
            symbol=self.native_symbol,
            side=self.side,
            ticket=self.ticket,
        )

    @property
    def lane_key(self) -> str:
        """The venue's own position lookup key: exchange/account/symbol/side.

        Used to match a confirmed position against a fresh read when the
        venue does not expose a ticket.  It is deliberately *not* used as a
        write target.
        """
        return "|".join(
            (
                str(self.exchange or "").strip(),
                str(self.account or "").strip(),
                normalize_native_symbol(self.native_symbol, self.native_symbol),
                normalize_identity_side(self.side),
            )
        )

    @property
    def symbol_for_write(self) -> str:
        """The symbol this target's write request must carry."""
        return str(self.write_symbol or self.native_symbol or "").strip()


@dataclass
class Exclusion:
    """A position or account that will NOT be modified, with the reason."""

    exchange: str
    account: str
    account_label: str = ""
    native_symbol: str = ""
    reason: str = ""
    identity: str = ""


@dataclass
class ProtectionPlan:
    """The complete, confirmed description of one aggregate protection job."""

    operation: str
    instrument_key: str
    direction: str
    requested_price: Optional[Decimal]
    rounded_price: Optional[Decimal]
    tick: Optional[Decimal]
    price_changed: bool = False
    targets: List[ProtectionTarget] = field(default_factory=list)
    exclusions: List[Exclusion] = field(default_factory=list)
    coverage_incomplete: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    preview_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def is_removal(self) -> bool:
        return is_removal(self.operation)

    @property
    def leg(self) -> str:
        return operation_leg(self.operation)

    @property
    def other_leg(self) -> str:
        return operation_other_leg(self.operation)

    @property
    def account_count(self) -> int:
        return len({(t.exchange, t.account) for t in self.targets})

    @property
    def position_count(self) -> int:
        return len(self.targets)

    def quantity_by_unit(self) -> Dict[str, Decimal]:
        """Total quantity, kept separate per unit.

        MT5 positions are CFD lots and must never be summed with a
        cryptocurrency quantity.
        """
        totals: Dict[str, Decimal] = {}
        for target in self.targets:
            if target.size is None:
                continue
            unit = target.unit or "?"
            totals[unit] = totals.get(unit, Decimal("0")) + target.size
        return totals

    def accounts(self) -> List[Tuple[str, str, str]]:
        """Return ``(exchange, account, label)`` for every targeted account."""
        seen: Dict[Tuple[str, str], str] = {}
        for target in self.targets:
            key = (target.exchange, target.account)
            if key not in seen:
                seen[key] = target.account_label or target.account
        return [(e, a, lbl) for (e, a), lbl in sorted(seen.items())]


def _decimal(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError, TypeError):
        return None


def effective_price(
    plan: ProtectionPlan, target: ProtectionTarget
) -> Optional[Decimal]:
    """The price this target will actually be written with.

    A venue's own tick size wins; the plan price is the fallback.  Every
    target in one plan can carry a different price because the venues have
    different tick sizes.
    """
    if target.rounded_price is not None:
        return target.rounded_price
    return plan.rounded_price


def leg_price(target: ProtectionTarget, leg: str) -> Optional[Decimal]:
    """Return the target's current price on ``leg``."""
    if leg == "tp":
        return target.existing_tp
    return target.existing_sl


def leg_count(target: ProtectionTarget, leg: str) -> Optional[int]:
    """Return how many protective orders the target has on ``leg``."""
    if leg == "tp":
        return target.existing_tp_count
    return target.existing_sl_count


def protection_state_key(target: ProtectionTarget) -> Tuple[Any, ...]:
    """The protection state used to detect a change before the write.

    Both the *prices* and the *counts* matter: a count change means a
    duplicate appeared or disappeared, which changes the write semantics.
    """
    return (
        target.existing_tp,
        target.existing_tp_count,
        target.existing_sl,
        target.existing_sl_count,
    )


def build_plan(
    *,
    operation: str,
    instrument_key: str,
    direction: str,
    price: Any,
    candidates: Sequence[ProtectionTarget],
    eligible_exchanges: Optional[Iterable[str]] = None,
    coverage_incomplete: Optional[Sequence[str]] = None,
    tick: Optional[Decimal] = None,
) -> ProtectionPlan:
    """Build the confirmed plan for one aggregate protection operation.

    ``candidates`` are the positions that matched the instrument *and* the
    direction.  Anything that cannot be written safely becomes an explicit
    :class:`Exclusion` — never a silent drop.
    """
    if operation not in OPERATIONS:
        raise ValueError(f"unsupported operation: {operation!r}")
    wanted_direction = normalize_direction(direction)
    if wanted_direction is None:
        raise ValueError(f"unsupported direction: {direction!r}")

    eligible = None
    if eligible_exchanges is not None:
        eligible = {str(e).strip().lower() for e in eligible_exchanges}

    plan = ProtectionPlan(
        operation=operation,
        instrument_key=instrument_key,
        direction=wanted_direction,
        requested_price=None,
        rounded_price=None,
        tick=tick,
    )

    if not is_removal(operation):
        rounded = round_to_tick(price, tick)
        plan.requested_price = rounded.requested
        plan.rounded_price = rounded.rounded
        plan.tick = rounded.tick
        plan.price_changed = rounded.changed
        if rounded.error:
            plan.warnings.append(rounded.error)

    for candidate in candidates:
        exchange = str(candidate.exchange or "").strip().lower()
        account = str(candidate.account or "").strip()
        native_symbol = str(candidate.native_symbol or "").strip()
        label = candidate.account_label or account

        if not native_symbol:
            plan.exclusions.append(
                Exclusion(exchange, account, label, native_symbol,
                          "no native exchange symbol — refusing to guess", "")
            )
            continue

        ok, reason = exchange_eligibility(exchange)
        if not ok:
            plan.exclusions.append(
                Exclusion(exchange, account, label, native_symbol, reason, candidate.identity)
            )
            continue
        if eligible is not None and exchange not in eligible:
            plan.exclusions.append(
                Exclusion(
                    exchange, account, label, native_symbol,
                    "exchange is not eligible for aggregate protection",
                    candidate.identity,
                )
            )
            continue

        if not direction_matches(wanted_direction, candidate.side):
            plan.exclusions.append(
                Exclusion(
                    exchange, account, label, native_symbol,
                    f"position is {candidate.side or 'unknown'}, not "
                    f"{position_side_label(wanted_direction).lower()}",
                    candidate.identity,
                )
            )
            continue

        if not is_removal(operation):
            # Validate the REQUESTED price here; each venue's own tick is
            # applied later (per lane) and re-validated before the write.
            if plan.requested_price is None or plan.requested_price <= 0:
                plan.exclusions.append(
                    Exclusion(exchange, account, label, native_symbol,
                              "no usable price for this operation", candidate.identity)
                )
                continue
            problem = validate_trigger_price(
                operation=operation,
                price=plan.requested_price,
                position_side=candidate.side,
                reference_price=candidate.reference_price,
            )
            if problem:
                plan.exclusions.append(
                    Exclusion(exchange, account, label, native_symbol, problem, candidate.identity)
                )
                continue

        plan.targets.append(candidate)

    plan.coverage_incomplete = [str(c) for c in (coverage_incomplete or [])]
    return plan


def changed_since_confirmation(
    planned: ProtectionTarget, current: ProtectionTarget
) -> Optional[str]:
    """Return the reason ``current`` no longer matches ``planned``.

    ``None`` means the position is unchanged and safe to write.
    """
    if normalize_native_symbol(
        planned.native_symbol, planned.native_symbol
    ) != normalize_native_symbol(current.native_symbol, current.native_symbol):
        return "native symbol changed"
    if normalize_identity_side(planned.side) != normalize_identity_side(current.side):
        return "position direction changed"
    if planned.ticket != current.ticket:
        return "position ticket changed"
    if planned.size is not None and current.size is not None and planned.size != current.size:
        return "position size changed"
    if protection_state_key(planned) != protection_state_key(current):
        return "existing protection changed"
    return None


def select_unchanged(
    plan: ProtectionPlan, current_by_identity: Dict[str, ProtectionTarget]
) -> Tuple[List[ProtectionTarget], List[Exclusion]]:
    """Re-select the plan's targets against a fresh read.

    Returns the targets that are still safe to write and the exclusions for
    everything that changed or vanished.  A position that is *not* in the
    confirmed plan is never added — only plan members can be written.
    """
    safe: List[ProtectionTarget] = []
    skipped: List[Exclusion] = []
    for planned in plan.targets:
        current = current_by_identity.get(planned.identity)
        if current is None:
            skipped.append(
                Exclusion(
                    planned.exchange, planned.account, planned.account_label,
                    planned.native_symbol, "position no longer exists", planned.identity,
                )
            )
            continue
        reason = changed_since_confirmation(planned, current)
        if reason is not None:
            skipped.append(
                Exclusion(
                    planned.exchange, planned.account, planned.account_label,
                    planned.native_symbol, reason, planned.identity,
                )
            )
            continue
        safe.append(current)
    return safe, skipped


def match_fresh(
    planned: ProtectionTarget, fresh: Sequence[ProtectionTarget]
) -> Tuple[Optional[ProtectionTarget], Optional[str]]:
    """Find the fresh-read position that corresponds to ``planned``.

    Returns ``(match, reason)``.  ``match`` is ``None`` when the position
    cannot be addressed safely; ``reason`` then says exactly WHY.

    A ticket is the exact match when both sides have one.  When the venue
    does not expose a ticket, the exchange/account/symbol/side lane is used
    — which is precisely as precise as the venue's own position lookup.  A
    lane that matches more than one live position is ambiguous and is
    refused rather than guessed.

    The miss reasons are DISTINCT so the operator can tell a genuinely
    closed position apart from an identity mismatch:

    ``native symbol differs``   the venue reports a different market
    ``position direction differs`` the side changed
    ``position no longer exists`` the position really is gone
    ``several live positions match the confirmed one``  ambiguous
    ``position ticket is no longer reported``  the venue stopped reporting it
    """
    if planned.ticket:
        for candidate in fresh:
            if candidate.ticket and candidate.ticket == planned.ticket:
                return candidate, None
            # A multi-ticket position reports the ticket inside its list.
            if candidate.tickets and planned.ticket in candidate.tickets:
                return candidate, None
        # An EMPTY fresh read is a successful read that proves the account
        # holds no positions at all, so the confirmed position is gone.
        if not fresh:
            return None, "position no longer exists"
        # The confirmed position had a ticket and the fresh read does not:
        # the venue stopped reporting it, so the position cannot be
        # addressed exactly and must not be written blindly.
        return None, "position ticket is no longer reported"

    planned_symbol = normalize_native_symbol(planned.native_symbol,
                                              planned.native_symbol)
    planned_side = normalize_identity_side(planned.side)

    # A live position on the SAME market and side is the candidate, even when
    # the venue published the market under a different alias.  The alias
    # difference is reported, not silently accepted.
    same_market: List[ProtectionTarget] = []
    for candidate in fresh:
        candidate_symbol = normalize_native_symbol(candidate.native_symbol,
                                                   candidate.native_symbol)
        if candidate_symbol != planned_symbol:
            continue
        if normalize_identity_side(candidate.side) != planned_side:
            continue
        same_market.append(candidate)

    if len(same_market) == 1:
        return same_market[0], None
    if len(same_market) > 1:
        return None, "several live positions match the confirmed one"

    # No exact match.  Establish WHY, without ever claiming the position
    # closed when the read only proved that the identity did not line up.
    same_side_other_symbol = [
        c for c in fresh
        if normalize_identity_side(c.side) == planned_side
    ]
    same_symbol_other_side = [
        c for c in fresh
        if normalize_native_symbol(c.native_symbol, c.native_symbol)
        == planned_symbol
    ]
    if same_symbol_other_side:
        live_side = normalize_identity_side(same_symbol_other_side[0].side)
        return None, (
            "position direction differs "
            "(confirmed %s, live %s)" % (planned_side, live_side)
        )
    if same_side_other_symbol:
        live_symbol = normalize_native_symbol(
            same_side_other_symbol[0].native_symbol,
            same_side_other_symbol[0].native_symbol,
        )
        return None, (
            "native symbol differs "
            "(confirmed %s, live %s)" % (planned_symbol, live_symbol)
        )
    return None, "position no longer exists"


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


OUTCOME_CONFIRMED = "confirmed"
OUTCOME_FAILED = "failed"
OUTCOME_SKIPPED = "skipped"
OUTCOME_UNSUPPORTED = "unsupported"
OUTCOME_UNCERTAIN = "uncertain"

#: The position could not be addressed because the report and the live
#: position describe it differently (symbol, side or ticket).  The position
#: is NOT known to have closed, so it is reported separately from a genuine
#: closure and never counted as a modification.
OUTCOME_IDENTITY_MISMATCH = "identity_mismatch"

#: The position was verified as no longer open by a successful read.
OUTCOME_CLOSED = "closed"

#: The position could not be read before or after the write.  A failed read
#: is never evidence that a position closed.
OUTCOME_READ_FAILED = "read_failed"


OUTCOMES = (
    OUTCOME_CONFIRMED,
    OUTCOME_FAILED,
    OUTCOME_SKIPPED,
    OUTCOME_UNSUPPORTED,
    OUTCOME_UNCERTAIN,
    OUTCOME_IDENTITY_MISMATCH,
    OUTCOME_CLOSED,
    OUTCOME_READ_FAILED,
)


@dataclass
class ProtectionOutcome:
    """The result of one protection write attempt."""

    outcome: str
    exchange: str
    account: str
    account_label: str = ""
    native_symbol: str = ""
    ticket: Optional[str] = None
    operation: str = ""
    price: Optional[str] = None
    message: str = ""
    code: str = ""
    verified: bool = False
    tp_after: Optional[Decimal] = None
    sl_after: Optional[Decimal] = None
    #: The exact identity of the position this outcome belongs to.  It is
    #: copied from the target rather than rebuilt, so an outcome can never
    #: be matched against the wrong position.
    target_identity: str = ""
    side: str = ""

    @property
    def identity(self) -> str:
        """The identity of the position this outcome belongs to."""
        return self.target_identity


def classify_write_result(
    *,
    response: Any,
    operation: str,
    leg: str,
    expected_price: Optional[Decimal],
    removal: bool,
) -> Tuple[str, str, bool]:
    """Classify a raw agent response into an outcome.

    Returns ``(outcome, message, verified)``.  A response that reports
    success but not verification is *uncertain*, never confirmed — the
    exchange-side state is what decides, not the API ack.
    """
    success = bool(getattr(response, "success", False))
    error = getattr(response, "error", None)
    code = str(getattr(error, "code", "") or "") if error is not None else ""
    message = str(getattr(error, "message", "") or "") if error is not None else ""
    action = getattr(response, "position_action", None)

    from .confirmation import pending_receipt
    data = getattr(response, "data", None) or {}
    pending = pending_receipt(response, data.get("operation_id", ""))
    if pending:
        return OUTCOME_UNCERTAIN, pending["message"], False
    if not success:
        if code in {"NOT_IMPLEMENTED", "UNSUPPORTED", "OPERATION_UNSUPPORTED"}:
            return OUTCOME_UNSUPPORTED, message or code, False
        if code == "RATE_LIMITED":
            # A throttled write is AMBIGUOUS: the venue may have accepted
            # it before refusing.  It is *uncertain*, not *failed*, so it
            # is never retried automatically and is always reconciled.
            return (
                OUTCOME_UNCERTAIN,
                message or "write was refused by the venue's rate limit",
                False,
            )
        return OUTCOME_FAILED, message or code or "write failed", False

    if action is None:
        # No position action means the write could not be proven at all.
        return OUTCOME_UNCERTAIN, message or "no position action returned", False

    verified = bool(getattr(action, "verified", False))
    removed = bool(getattr(action, "removed", False))
    status = str(getattr(action, "status", "") or "")
    act_msg = str(getattr(action, "message", "") or "") or message

    if removal:
        if removed and verified:
            return OUTCOME_CONFIRMED, act_msg or "removed", True
        if status == "success" and not removed:
            # Nothing was there to remove — the desired end state holds.
            return OUTCOME_CONFIRMED, act_msg or "nothing to remove", True
        return OUTCOME_UNCERTAIN, act_msg or "removal not verified", False

    if not verified:
        return OUTCOME_UNCERTAIN, act_msg or "submitted but not verified", False
    got = _decimal(getattr(action, "price", None))
    if expected_price is not None and got is not None and got != expected_price:
        return (
            OUTCOME_UNCERTAIN,
            f"exchange reports {got} but {expected_price} was requested",
            False,
        )
    return OUTCOME_CONFIRMED, act_msg or "applied", True


def classify_verification(
    *,
    after: Optional[ProtectionTarget],
    expected_price: Optional[Decimal],
    leg: str,
    removal: bool,
) -> Tuple[str, str]:
    """Classify the post-write verification read.

    The verification read is authoritative.  A read that failed is
    *uncertain*; a read that shows the wrong value is *failed*.
    """
    if after is None:
        return OUTCOME_UNCERTAIN, "verification read did not return the position"
    current = leg_price(after, leg)
    if removal:
        if current is None or current <= 0:
            return OUTCOME_CONFIRMED, f"{leg.upper()} is absent"
        return OUTCOME_FAILED, f"{leg.upper()} still present at {current}"
    if current is None:
        return OUTCOME_FAILED, f"{leg.upper()} was not found after the write"
    if expected_price is not None and current != expected_price:
        return OUTCOME_FAILED, f"{leg.upper()} is {current}, expected {expected_price}"
    return OUTCOME_CONFIRMED, f"{leg.upper()} is {current}"


def other_leg_intact(
    *, after: Optional[ProtectionTarget], before: ProtectionTarget, leg: str
) -> Tuple[bool, str]:
    """Check the *opposite* leg survived the write.

    Returns ``(ok, message)``.  A lost opposite leg is a hard failure — it
    means the position was left unprotected.
    """
    other = other_leg_of(leg)
    expected = leg_price(before, other)
    if expected is None:
        return True, f"no {other.upper()} to preserve"
    if after is None:
        return False, f"cannot confirm {other.upper()} survived the write"
    actual = leg_price(after, other)
    if actual is None:
        return False, f"{other.upper()} was lost"
    if actual != expected:
        return False, f"{other.upper()} changed from {expected} to {actual}"
    return True, f"{other.upper()} preserved at {actual}"


def summarise_outcomes(outcomes: Sequence[ProtectionOutcome]) -> Dict[str, int]:
    """Count the outcomes per bucket, always including every bucket."""
    counts = {bucket: 0 for bucket in OUTCOMES}
    for outcome in outcomes:
        bucket = outcome.outcome if outcome.outcome in counts else OUTCOME_UNCERTAIN
        counts[bucket] += 1
    return counts
