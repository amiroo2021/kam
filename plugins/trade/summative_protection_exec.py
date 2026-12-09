"""Execution engine for aggregate Take Profit / Stop Loss management.

The engine is deliberately separate from the Telegram transport and from the
read-only portfolio collector.  It owns:

* the **fresh read** immediately before any write,
* the **overlap guard** that stops two jobs touching the same account /
  instrument / position (across Telegram sessions),
* **bounded concurrency** with per-venue serialization,
* **per-account timeout** and bounded ``MT5_BUSY`` retry,
* the **post-write verification** read that decides the final outcome.

The actual write is delegated to the exchange agent's existing ``set_tp`` /
``set_sl`` operation.  No signing or venue protocol lives here.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from plugins.trade.summative_protection import (
    ELIGIBLE_EXCHANGES,
    OUTCOME_CLOSED,
    OUTCOME_CONFIRMED,
    OUTCOME_FAILED,
    OUTCOME_IDENTITY_MISMATCH,
    OUTCOME_READ_FAILED,
    OUTCOME_SKIPPED,
    OUTCOME_UNCERTAIN,
    OUTCOME_UNSUPPORTED,
    SERIALIZED_EXCHANGES,
    SERIALIZED_VENUE_OPERATIONS,
    DEFAULT_VENUE_CONCURRENCY,
    DEFAULT_VENUE_OPERATION_PAUSE_S,
    Exclusion,
    ProtectionOutcome,
    ProtectionPlan,
    ProtectionTarget,
    agent_operation,
    classify_verification,
    classify_write_result,
    effective_price,
    is_removal,
    match_fresh,
    normalize_identity_side,
    normalize_native_symbol,
    operation_leg,
    other_leg_intact,
    round_to_tick,
    select_unchanged,
)

#: Process-wide per-venue locks.  MT5 shares one bridge session per process
#: and answers a second concurrent request with ``MT5_BUSY``, so every MT5
#: interaction — read, write AND verification — must be serialized.  The lock
#: is process wide, so two Telegram sessions cannot interleave either.
_VENUE_LOCKS: Dict[str, threading.Lock] = {}
_VENUE_LOCKS_GUARD = threading.Lock()


def venue_lock(exchange: str) -> threading.Lock:
    """Return the process-wide lock for ``exchange``."""
    with _VENUE_LOCKS_GUARD:
        lock = _VENUE_LOCKS.get(exchange)
        if lock is None:
            lock = threading.Lock()
            _VENUE_LOCKS[exchange] = lock
        return lock


#: Default per-account wall-clock budget for one write plus its verification.
DEFAULT_ACCOUNT_TIMEOUT_S = 45.0

#: Default number of accounts written concurrently.
DEFAULT_MAX_CONCURRENCY = 4

#: How many times an ``MT5_BUSY`` response is retried before giving up.
DEFAULT_MT5_BUSY_RETRIES = 3

#: Backoff between ``MT5_BUSY`` retries.
MT5_BUSY_BACKOFF_S = 1.5


# ---------------------------------------------------------------------------
# Overlap guard
# ---------------------------------------------------------------------------


class ProtectionJobRegistry:
    """Guards against two protection jobs touching the same target.

    The registry is **process wide**, so two different Telegram sessions
    cannot start overlapping jobs on the same account / instrument /
    position.  A job claims every target identity it intends to write; a
    second job that would touch any of them is refused.

    The lock is released when the job finishes, so a later job can proceed.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claimed: Dict[str, str] = {}

    def claim(self, job_id: Any, identities: Sequence[str]) -> Tuple[bool, List[str]]:
        """Claim ``identities`` for ``job_id``.

        Returns ``(ok, conflicts)``.  When ``ok`` is False nothing is
        claimed and ``conflicts`` lists the identities already in use.
        """
        wanted = [str(i) for i in identities if i]
        with self._lock:
            conflicts = [i for i in wanted if i in self._claimed]
            if conflicts:
                return False, conflicts
            for identity in wanted:
                self._claimed[identity] = job_id
        return True, []

    def release(self, job_id: Any) -> None:
        """Release every identity claimed by ``job_id``."""
        with self._lock:
            for identity in [k for k, v in self._claimed.items() if v == job_id]:
                del self._claimed[identity]

    def active_for(self, job_id: Any) -> List[str]:
        """Return the identities currently claimed by ``job_id``."""
        with self._lock:
            return sorted(k for k, v in self._claimed.items() if v == job_id)


#: The process-wide registry used by the Telegram flow.
JOB_REGISTRY = ProtectionJobRegistry()


# ---------------------------------------------------------------------------
# Fresh read
# ---------------------------------------------------------------------------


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

def read_positions(
    desk: Any, exchange: str, account: str, *, timeout_s: float = 20.0
) -> Tuple[List[ProtectionTarget], Optional[str]]:
    """Read the live positions of one account.

    Returns ``(targets, error)``.  ``error`` is set when the read failed —
    the caller must then treat the account as *uncertain*, never as "no
    positions".
    """
    request = {"operation": "positions_orders", "exchange": exchange, "account": account}
    try:
        # Serialized venues (MT5) must not have a read in flight while a
        # write for the same venue is running: the bridge answers a second
        # concurrent request with MT5_BUSY.
        with venue_lock(exchange):
            response = desk.execute(request)
    except Exception as exc:  # noqa: BLE001
        return [], f"position read failed: {exc}"
    if not getattr(response, "success", False):
        error = getattr(response, "error", None)
        message = getattr(error, "message", None) if error is not None else None
        code = getattr(error, "code", None) if error is not None else None
        return [], f"position read failed: {message or code or 'unavailable'}"

    targets: List[ProtectionTarget] = []
    for position in list(getattr(response, "positions", None) or []):
        # The native symbol and the side MUST be derived exactly the way the
        # plan derives them, otherwise the identity comparison fails for
        # every position and the job writes nothing.  The shared helpers are
        # the single definition used by candidate construction, plan
        # construction, fresh-position validation, execution target
        # resolution and post-write verification.
        native_symbol = normalize_native_symbol(
            getattr(position, "exchange_instrument", None),
            getattr(position, "symbol", None),
        )
        if not native_symbol:
            continue
        # The symbol the venue's write operation expects.  It is the
        # display symbol the venue published; the venue maps it to its own
        # native market internally where the two differ.
        write_symbol = str(getattr(position, "symbol", "") or "").strip() or None
        side = normalize_identity_side(getattr(position, "side", None))
        size = _decimal(getattr(position, "size", None))
        if size is None:
            continue
        tickets = getattr(position, "tickets", None)
        ticket_list = (
            [str(t) for t in tickets if t not in (None, "")]
            if isinstance(tickets, (list, tuple))
            else []
        )
        ticket = getattr(position, "ticket", None)
        if ticket in (None, ""):
            ticket = ticket_list[0] if len(ticket_list) == 1 else None
        tp_count = getattr(position, "tp_count", None)
        sl_count = getattr(position, "sl_count", None)
        target = ProtectionTarget(
            exchange=exchange,
            account=account,
            account_label=account,
            native_symbol=native_symbol,
            write_symbol=write_symbol,
            side=side,
            ticket=str(ticket) if ticket not in (None, "") else None,
            tickets=ticket_list or None,
            size=abs(size),
            entry_price=_decimal(getattr(position, "entry_price", None)),
            mark=_decimal(getattr(position, "mark", None)),
            existing_tp=_decimal(getattr(position, "tp", None)),
            existing_tp_count=int(tp_count) if isinstance(tp_count, int) else None,
            existing_sl=_decimal(getattr(position, "sl", None)),
            existing_sl_count=int(sl_count) if isinstance(sl_count, int) else None,
            reference_price=_decimal(getattr(position, "mark", None))
            or _decimal(getattr(position, "entry_price", None)),
        )
        targets.append(target)
    return targets, None


def index_by_identity(targets: Sequence[ProtectionTarget]) -> Dict[str, ProtectionTarget]:
    """Index targets by their exact write identity."""
    return {t.identity: t for t in targets}


def fetch_ticks(
    desk: Any, exchange: str, account: str, symbol: str
) -> Optional[Decimal]:
    """Fetch the venue's tick size for one instrument.

    The tick comes from the agent's ``resolve_instrument`` operation, which
    every eligible agent implements.  A venue that cannot report a tick
    returns ``None`` — the price is then passed through unchanged and the
    venue is the authority on rounding.
    """
    request = {
        "operation": "resolve_instrument",
        "exchange": exchange,
        "account": account,
        "symbol": symbol,
    }
    try:
        response = desk.execute(request)
    except Exception:  # noqa: BLE001
        return None
    if not getattr(response, "success", False):
        return None
    instrument = getattr(response, "instrument", None)
    if instrument is None:
        return None
    value = _decimal(getattr(instrument, "price_increment", None))
    if value is None or value <= 0:
        return None
    return value


def fetch_ticks_for_plan(
    desk: Any, plan: ProtectionPlan
) -> Dict[str, Optional[Decimal]]:
    """Fetch the tick size for every (exchange, account, symbol) in the plan.

    The result is keyed by the venue lane so each account's own tick is used
    for its own price.  A venue that does not report a tick is recorded as
    ``None``, which leaves the price untouched for that lane only.
    """
    ticks: Dict[str, Optional[Decimal]] = {}
    for target in plan.targets:
        lane = f"{target.exchange}/{target.account}/{target.native_symbol}"
        if lane in ticks:
            continue
        ticks[lane] = fetch_ticks(
            desk, target.exchange, target.account, target.native_symbol
        )
    return ticks


def lane_tick_key(target: ProtectionTarget) -> str:
    """The key under which a target's lane tick is stored."""
    return f"{target.exchange}/{target.account}/{target.native_symbol}"


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def _is_mt5_busy(response: Any) -> bool:
    error = getattr(response, "error", None)
    if error is None:
        return False
    code = str(getattr(error, "code", "") or "").upper()
    message = str(getattr(error, "message", "") or "").upper()
    return code == "MT5_BUSY" or "MT5_BUSY" in message


def build_request(
    plan: ProtectionPlan, target: ProtectionTarget
) -> Dict[str, Any]:
    """Build the canonical request for one target.

    The write is addressed by the *native* symbol and, when the venue
    reports one, the native ticket.  A multi-ticket position is addressed by
    its full ticket list so the venue can act on every leg.
    """
    import uuid
    operation = agent_operation(plan.operation)
    request: Dict[str, Any] = {
        "operation": operation,
        "desk": "perp",
        "operation_id": uuid.uuid5(uuid.UUID(plan.preview_id), target.identity).hex,
        "exchange": target.exchange,
        "account": target.account,
        # The WRITE symbol is the one the venue's set_tp/set_sl handler
        # parses.  It is deliberately NOT the identity symbol: the native
        # symbol identifies the market for the exact-match comparison, while
        # the venue resolves its own market from the symbol it published.
        "symbol": target.symbol_for_write,
        "side": target.side,
    }
    if is_removal(plan.operation):
        request["price"] = "0"
    else:
        # Each venue has its own tick size, so the target carries the price
        # it will actually be written with.
        price = effective_price(plan, target)
        request["price"] = format(price, "f") if price is not None else ""
    if target.ticket:
        request["ticket"] = target.ticket
    tickets = list(target.tickets or [])
    if len(tickets) > 1:
        request["tickets"] = tickets
    return request


def _write_once(desk: Any, request: Dict[str, Any]) -> Any:
    request = dict(request)
    from plugins.trade.confirmation import apply_confirmation
    request = apply_confirmation(request)
    return desk.execute(request)


def write_target(
    desk: Any,
    plan: ProtectionPlan,
    target: ProtectionTarget,
    *,
    timeout_s: float = DEFAULT_ACCOUNT_TIMEOUT_S,
    mt5_busy_retries: int = DEFAULT_MT5_BUSY_RETRIES,
) -> ProtectionOutcome:
    """Write one protection change and classify the result.

    The write is **never** blindly retried: only an explicit ``MT5_BUSY``
    (which means the request was rejected *before* it reached the venue) is
    retried.  A timeout is reported as *uncertain* so the caller reconciles
    the real state instead of repeating the write.
    """
    operation = agent_operation(plan.operation)
    leg = operation_leg(plan.operation)
    removal = is_removal(plan.operation)

    # Defence in depth: a SET must never be written without a price that was
    # rounded to the venue's own tick.  The plan builder already excludes
    # such targets; this guards the write path if a plan is constructed or
    # reloaded by another route.
    if not removal:
        if target.tick is None:
            return ProtectionOutcome(
                outcome=OUTCOME_SKIPPED,
                exchange=target.exchange,
                account=target.account,
                account_label=target.account_label,
                native_symbol=target.native_symbol,
                ticket=target.ticket,
                operation=plan.operation,
                message=(
                    "no venue tick size, so the price cannot be rounded to a "
                    "valid trigger price - excluded rather than guessed"
                ),
                verified=False,
                target_identity=target.identity,
                side=target.side,
            )
        rounded = round_to_tick(plan.requested_price, target.tick)
        if not rounded.usable:
            return ProtectionOutcome(
                outcome=OUTCOME_SKIPPED,
                exchange=target.exchange,
                account=target.account,
                account_label=target.account_label,
                native_symbol=target.native_symbol,
                ticket=target.ticket,
                operation=plan.operation,
                message=rounded.error or "price cannot be rounded to the venue tick",
                verified=False,
                target_identity=target.identity,
                side=target.side,
            )

    expected = None if removal else effective_price(plan, target)
    request = build_request(plan, target)

    response = None
    attempts = 0
    max_attempts = (mt5_busy_retries + 1) if target.exchange in SERIALIZED_EXCHANGES else 1
    while True:
        attempts += 1
        try:
            # The venue lock is held for the write itself, so a serialized
            # venue never sees two requests in flight.
            with venue_lock(target.exchange):
                response = _write_with_timeout(desk, request, timeout_s)
        except FuturesTimeout:
            # A timeout is NOT safe to retry: the write may have landed.
            return ProtectionOutcome(
                outcome=OUTCOME_UNCERTAIN,
                exchange=target.exchange,
                account=target.account,
                account_label=target.account_label,
                native_symbol=target.native_symbol,
                ticket=target.ticket,
                operation=plan.operation,
                message=(
                    "write timed out — the exchange state must be reconciled "
                    "before retrying"
                ),
                verified=False,
                target_identity=target.identity,
                side=target.side,
            )
        except Exception as exc:  # noqa: BLE001
            return ProtectionOutcome(
                outcome=OUTCOME_FAILED,
                exchange=target.exchange,
                account=target.account,
                account_label=target.account_label,
                native_symbol=target.native_symbol,
                ticket=target.ticket,
                operation=plan.operation,
                message=f"write failed: {exc}",
                verified=False,
                target_identity=target.identity,
                side=target.side,
            )
        if _is_mt5_busy(response) and attempts < max_attempts:
            time.sleep(MT5_BUSY_BACKOFF_S * attempts)
            continue
        break

    outcome, message, verified = classify_write_result(
        response=response,
        operation=plan.operation,
        leg=leg,
        expected_price=expected,
        removal=removal,
    )
    code = ""
    error = getattr(response, "error", None)
    if error is not None:
        code = str(getattr(error, "code", "") or "")
    return ProtectionOutcome(
        outcome=outcome,
        exchange=target.exchange,
        account=target.account,
        account_label=target.account_label,
        native_symbol=target.native_symbol,
        ticket=target.ticket,
        operation=plan.operation,
        price=(format(expected, "f") if expected is not None else "0"),
        message=message,
        code=code,
        verified=verified,
        target_identity=target.identity,
        side=target.side,
    )


def _write_with_timeout(desk: Any, request: Dict[str, Any], timeout_s: float) -> Any:
    """Run ``desk.execute`` with a wall-clock timeout.

    The desk call is synchronous, so it runs on a short-lived worker thread.
    A timeout abandons the wait — the thread may still finish, which is
    exactly why a timeout is reported as *uncertain* and never retried.

    The executor is deliberately **not** used as a context manager: leaving
    its ``with`` block would block on the worker thread and defeat the
    timeout entirely.
    """
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(_write_once, desk, request)
        try:
            return future.result(timeout=timeout_s)
        except FuturesTimeout:
            # Detach the worker so the caller returns immediately.  The
            # thread keeps running; its result is discarded on purpose.
            future.cancel()
            raise
    finally:
        # ``shutdown(wait=False)`` must not block on the running worker.
        pool.shutdown(wait=False)


# ---------------------------------------------------------------------------
# Job
# ---------------------------------------------------------------------------


@dataclass
class ProtectionJobResult:
    """The complete result of one aggregate protection job."""

    job_id: Any
    operation: str
    outcomes: List[ProtectionOutcome] = field(default_factory=list)
    exclusions: List[Exclusion] = field(default_factory=list)
    coverage_incomplete: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def counts(self) -> Dict[str, int]:
        from plugins.trade.summative_protection import summarise_outcomes

        return summarise_outcomes(self.outcomes)

    def confirmed(self) -> List[ProtectionOutcome]:
        return [o for o in self.outcomes if o.outcome == OUTCOME_CONFIRMED]

    def failed(self) -> List[ProtectionOutcome]:
        return [o for o in self.outcomes if o.outcome == OUTCOME_FAILED]

    def skipped(self) -> List[ProtectionOutcome]:
        return [o for o in self.outcomes if o.outcome == OUTCOME_SKIPPED]

    def unsupported(self) -> List[ProtectionOutcome]:
        return [o for o in self.outcomes if o.outcome == OUTCOME_UNSUPPORTED]

    def uncertain(self) -> List[ProtectionOutcome]:
        return [o for o in self.outcomes if o.outcome == OUTCOME_UNCERTAIN]


def run_protection_job(
    desk: Any,
    plan: ProtectionPlan,
    *,
    job_id: Any,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    account_timeout_s: float = DEFAULT_ACCOUNT_TIMEOUT_S,
    registry: Optional[ProtectionJobRegistry] = None,
) -> ProtectionJobResult:
    """Execute a confirmed plan.

    The sequence is always:

    1. re-read the live positions of every targeted account,
    2. drop every position whose identity, direction, size or protection
       state changed since the confirmation,
    3. write the remaining targets,
    4. re-read and verify each written target — **both** legs.
    """
    reg = registry or JOB_REGISTRY
    result = ProtectionJobResult(
        job_id=job_id,
        operation=plan.operation,
        exclusions=list(plan.exclusions),
        coverage_incomplete=list(plan.coverage_incomplete),
    )
    if not plan.targets:
        result.errors.append("no eligible positions to modify")
        return result

    # --- 1. fresh read ----------------------------------------------------
    accounts = plan.accounts()
    fresh: Dict[str, List[ProtectionTarget]] = {}
    read_errors: Dict[str, str] = {}
    for exchange, account, _label in accounts:
        targets, error = read_positions(desk, exchange, account)
        if error:
            read_errors[f"{exchange}/{account}"] = error
            continue
        fresh[f"{exchange}/{account}"] = targets

    for key, error in read_errors.items():
        result.errors.append(f"{key}: {error}")
        result.outcomes.append(
            ProtectionOutcome(
                # A failed read is NOT evidence that a position closed.  It is
                # reported as its own kind so it can never be mistaken for a
                # closure.
                outcome=OUTCOME_READ_FAILED,
                exchange=key.split("/", 1)[0],
                account=key.split("/", 1)[1] if "/" in key else key,
                operation=plan.operation,
                message=f"could not re-read positions before writing: {error}",
                verified=False,
                target_identity="",
            )
        )

    if progress:
        progress(
            {
                "phase": "read",
                "done": len(fresh),
                "total": len(accounts),
            }
        )

    # --- 2. re-select against the fresh read ------------------------------
    safe: List[ProtectionTarget] = []
    for planned in plan.targets:
        key = f"{planned.exchange}/{planned.account}"
        if key not in fresh:
            continue  # already reported as uncertain above
        current, miss_reason = match_fresh(planned, fresh[key])
        if current is None:
            reason = miss_reason or "position no longer exists"
            # A miss is NOT automatically a closure.  Only a reason that
            # proves the position is gone counts as closed; an identity
            # mismatch means the report and the live position describe the
            # position differently and the position was NOT modified.
            kind = _classify_miss(reason)
            result.exclusions.append(
                Exclusion(
                    planned.exchange, planned.account, planned.account_label,
                    planned.native_symbol, reason, planned.identity,
                )
            )
            result.outcomes.append(
                ProtectionOutcome(
                    outcome=kind,
                    exchange=planned.exchange,
                    account=planned.account,
                    account_label=planned.account_label,
                    native_symbol=planned.native_symbol,
                    ticket=planned.ticket,
                    operation=plan.operation,
                    message=reason,
                    verified=False,
                    target_identity=planned.identity,
                    side=planned.side,
                )
            )
            continue
        # The write must address the position exactly as it was confirmed.
        # The fresh read may not carry the ticket (the venue reports it only
        # on some operations), so the confirmed ticket is carried over.
        if planned.ticket and not current.ticket:
            current.ticket = planned.ticket
        if planned.tickets and not current.tickets:
            current.tickets = list(planned.tickets)
        # The rounded price belongs to the confirmed plan: it was computed
        # from this venue's tick size and must not be recomputed from a
        # fresh read that carries no tick information.
        if planned.rounded_price is not None:
            current.rounded_price = planned.rounded_price
        if planned.tick is not None:
            current.tick = planned.tick
        reason = _changed_reason(planned, current)
        if reason:
            result.exclusions.append(
                Exclusion(
                    planned.exchange, planned.account, planned.account_label,
                    planned.native_symbol, reason, planned.identity,
                )
            )
            result.outcomes.append(
                ProtectionOutcome(
                    outcome=OUTCOME_SKIPPED,
                    exchange=planned.exchange,
                    account=planned.account,
                    account_label=planned.account_label,
                    native_symbol=planned.native_symbol,
                    ticket=planned.ticket,
                    operation=plan.operation,
                    message=reason,
                    verified=False,
                    target_identity=planned.identity,
                    side=planned.side,
                )
            )
            continue
        safe.append(planned)  # Fresh read verifies eligibility, not new write parameters.

    if not safe:
        # Say WHY nothing was written.  "changed" was wrong for a position
        # that was merely described differently, and it hid the fact that no
        # write was dispatched at all.
        reasons = Counter(
            _classify_miss(o.message) for o in result.outcomes
            if o.outcome in (
                OUTCOME_SKIPPED, OUTCOME_CLOSED, OUTCOME_IDENTITY_MISMATCH,
            )
        )
        detail = ", ".join(
            "%s: %d" % (bucket, count)
            for bucket, count in sorted(reasons.items())
        ) or "no target could be matched"
        result.errors.append(
            "no position could be safely matched before execution "
            "(%s); nothing was written" % detail
        )
        return result

    # --- 3. overlap guard -------------------------------------------------
    ok, conflicts = reg.claim(job_id, [t.identity for t in safe])
    if not ok:
        result.errors.append(
            "another protection job is already modifying: " + ", ".join(conflicts[:5])
        )
        for target in safe:
            result.outcomes.append(
                ProtectionOutcome(
                    outcome=OUTCOME_SKIPPED,
                    exchange=target.exchange,
                    account=target.account,
                    account_label=target.account_label,
                    native_symbol=target.native_symbol,
                    ticket=target.ticket,
                    operation=plan.operation,
                    message="an overlapping protection job is already running",
                    verified=False,
                    target_identity=target.identity,
                    side=target.side,
                )
            )
        return result

    try:
        # --- 4. write -----------------------------------------------------
        outcomes = _execute_targets(
            desk,
            plan,
            safe,
            progress=progress,
            max_concurrency=max_concurrency,
            account_timeout_s=account_timeout_s,
        )

        # --- 5. verify ----------------------------------------------------
        # The verification read is authoritative: it REPLACES the write
        # outcome for the same target.  A target therefore ends with exactly
        # one outcome, never two.
        verified = _verify_targets(desk, plan, safe, outcomes, progress=progress)
        # A verified target supersedes its write outcome — but only when the
        # write itself did not already end in an unknown state.  A timed-out
        # write stays *uncertain*: the verification read cannot prove what
        # the venue did with a request whose fate is unknown.
        write_unknown = {
            o.target_identity
            for o in outcomes
            if o.outcome == OUTCOME_UNCERTAIN and o.target_identity
        }
        verified_ids = {
            o.target_identity
            for o in verified
            if o.target_identity and o.target_identity not in write_unknown
        }
        merged = [o for o in outcomes if o.target_identity not in verified_ids]
        merged.extend(o for o in verified if o.target_identity not in write_unknown)
        result.outcomes.extend(merged)
    finally:
        reg.release(job_id)

    return result


def _classify_miss(reason: str) -> str:
    """Classify a fresh-read miss into a distinct outcome kind.

    The distinction matters operationally:

    * ``position no longer exists`` is the ONLY reason that proves the
      position closed, so it maps to ``OUTCOME_CLOSED``.
    * a symbol, side or ticket mismatch means the report and the live
      position describe the position differently.  The position is NOT known
      to have closed and was NOT modified, so it maps to
      ``OUTCOME_IDENTITY_MISMATCH``.
    * an ambiguous match means the identity could not be resolved safely.

    Every other reason is a deliberate skip.
    """
    text = str(reason or "").strip().lower()
    if not text:
        return OUTCOME_IDENTITY_MISMATCH
    if text.startswith("position no longer exists"):
        return OUTCOME_CLOSED
    if (
        "native symbol differs" in text
        or "direction differs" in text
        or "ticket is no longer reported" in text
        or "several live positions match" in text
    ):
        return OUTCOME_IDENTITY_MISMATCH
    return OUTCOME_SKIPPED


def _changed_reason(planned: ProtectionTarget, current: ProtectionTarget) -> Optional[str]:
    from plugins.trade.summative_protection import changed_since_confirmation

    return changed_since_confirmation(planned, current)


def _execute_targets(
    desk: Any,
    plan: ProtectionPlan,
    targets: Sequence[ProtectionTarget],
    *,
    progress: Optional[Callable[[Dict[str, Any]], None]],
    max_concurrency: int,
    account_timeout_s: float,
) -> List[ProtectionOutcome]:
    """Write the targets, honouring per-venue serialization and pacing.

    MT5 shares one bridge session per process and fails fast with
    ``MT5_BUSY``, so its targets run strictly one at a time.

    Nado is serialized for the same *kind* of reason: one aggregate job
    on Nado produces a burst of requests from one IP address against a
    venue whose query budget is per IP, and its gateway and trigger
    service are separate hosts.  Nado targets therefore run one account
    at a time, with a configurable pause between consecutive operations.

    Every OTHER venue keeps the bounded concurrency it had, and
    concurrency BETWEEN independent venues is preserved: apex, bulk,
    pacifica and rise still run at the same time as each other and as
    Nado.  Only accounts of the SAME venue are affected.
    """
    outcomes: List[ProtectionOutcome] = []
    serialized = [
        t for t in targets if t.exchange in SERIALIZED_VENUE_OPERATIONS
    ]
    concurrent = [
        t for t in targets if t.exchange not in SERIALIZED_VENUE_OPERATIONS
    ]

    done = 0
    total = len(targets)

    if serialized:
        # Group by venue so the pause is applied BETWEEN two operations
        # of the same venue, not between two different venues.
        by_venue: Dict[str, List[ProtectionTarget]] = {}
        for target in serialized:
            by_venue.setdefault(target.exchange, []).append(target)
        for exchange in sorted(by_venue):
            pause = float(DEFAULT_VENUE_OPERATION_PAUSE_S.get(exchange, 0.0) or 0.0)
            first = True
            for target in by_venue[exchange]:
                if not first and pause > 0:
                    time.sleep(pause)
                first = False
                outcomes.append(
                    write_target(desk, plan, target, timeout_s=account_timeout_s)
                )
                done += 1
                if progress:
                    progress({"phase": "write", "done": done, "total": total,
                              "current": f"{target.exchange}/{target.account}"})

    if concurrent:
        # The concurrency limit applies PER VENUE.  A venue with a lower
        # cap must not have more of its own accounts in flight at once,
        # while accounts of DIFFERENT venues still run concurrently.
        by_venue = {}
        for target in concurrent:
            by_venue.setdefault(target.exchange, []).append(target)
        venues = sorted(by_venue)
        if len(venues) == 1:
            groups = [(venues[0], by_venue[venues[0]])]
        else:
            groups = [(v, by_venue[v]) for v in venues]
        # One worker per venue keeps the venues independent; the per
        # venue cap is enforced by running that venue's accounts in
        # order inside its own worker.
        workers = max(1, min(int(max_concurrency), len(groups)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = []
            for exchange, venue_targets in groups:
                cap = int(DEFAULT_VENUE_CONCURRENCY.get(exchange, max_concurrency) or 1)
                cap = max(1, cap)
                futures.append(
                    pool.submit(
                        _write_venue_group,
                        desk,
                        plan,
                        venue_targets,
                        cap,
                        account_timeout_s,
                    )
                )
            for future in futures:
                try:
                    outcomes.extend(future.result())
                except Exception as exc:  # noqa: BLE001
                    outcomes.append(
                        ProtectionOutcome(
                            outcome=OUTCOME_FAILED,
                            exchange=plan.targets[0].exchange if plan.targets else "",
                            account="",
                            account_label="",
                            native_symbol="",
                            ticket=None,
                            operation=plan.operation,
                            message=f"write failed: {exc}",
                            verified=False,
                            target_identity="",
                            side="",
                        )
                    )
            done = len(outcomes)
            if progress:
                progress({"phase": "write", "done": done, "total": total,
                          "current": "write phase complete"})

    return outcomes


def _write_venue_group(
    desk: Any,
    plan: ProtectionPlan,
    targets: Sequence[ProtectionTarget],
    cap: int,
    account_timeout_s: float,
) -> List[ProtectionOutcome]:
    """Write the accounts of ONE venue, honouring that venue's cap.

    Accounts of the same venue run in order, ``cap`` at a time.  The
    venue's own request pacing (the shared Nado limiter) shapes the
    individual requests.
    """
    out: List[ProtectionOutcome] = []
    if cap <= 1:
        for target in targets:
            out.append(write_target(desk, plan, target, timeout_s=account_timeout_s))
        return out
    with ThreadPoolExecutor(max_workers=min(cap, len(targets))) as pool:
        futures = {
            pool.submit(
                write_target, desk, plan, target, timeout_s=account_timeout_s
            ): target
            for target in targets
        }
        for future, target in futures.items():
            try:
                out.append(future.result())
            except Exception as exc:  # noqa: BLE001
                out.append(
                    ProtectionOutcome(
                        outcome=OUTCOME_FAILED,
                        exchange=target.exchange,
                        account=target.account,
                        account_label=target.account_label,
                        native_symbol=target.native_symbol,
                        ticket=target.ticket,
                        operation=plan.operation,
                        message=f"write failed: {exc}",
                        verified=False,
                        target_identity=target.identity,
                        side=target.side,
                    )
                )
    return out


def _verify_targets(
    desk: Any,
    plan: ProtectionPlan,
    targets: Sequence[ProtectionTarget],
    outcomes: Sequence[ProtectionOutcome],
    *,
    progress: Optional[Callable[[Dict[str, Any]], None]],
) -> List[ProtectionOutcome]:
    """Re-read every written target and verify **both** legs.

    The verification read is authoritative.  A target whose read failed is
    *uncertain*; a target whose opposite leg disappeared is a *failure*.
    """
    leg = operation_leg(plan.operation)
    removal = is_removal(plan.operation)
    # Only a write that the venue acknowledged (or that timed out with an
    # unknown outcome) is verified.  A write that already failed is not
    # re-read: the outcome is final.
    written = {
        o.target_identity
        for o in outcomes
        if o.outcome in (OUTCOME_CONFIRMED, OUTCOME_UNCERTAIN) and o.target_identity
    }

    verified: List[ProtectionOutcome] = []
    done = 0
    total = len(targets)
    for target in targets:
        if target.identity not in written:
            continue
        # Each venue has its own tick size, so the expected price is the one
        # this target was actually written with.
        expected = None if removal else effective_price(plan, target)
        after, error = read_positions(desk, target.exchange, target.account)
        done += 1
        if progress:
            progress({"phase": "verify", "done": done, "total": total,
                      "current": f"{target.exchange}/{target.account}"})
        if error:
            verified.append(
                ProtectionOutcome(
                    outcome=OUTCOME_UNCERTAIN,
                    exchange=target.exchange,
                    account=target.account,
                    account_label=target.account_label,
                    native_symbol=target.native_symbol,
                    ticket=target.ticket,
                    operation=plan.operation,
                    message=f"verification read failed: {error}",
                    verified=False,
                )
            )
            continue
        current, _miss = match_fresh(target, after)
        outcome, message = classify_verification(
            after=current, expected_price=expected, leg=leg, removal=removal
        )
        if outcome == OUTCOME_CONFIRMED:
            intact, detail = other_leg_intact(after=current, before=target, leg=leg)
            if not intact:
                outcome = OUTCOME_FAILED
                message = f"{message}; {detail}"
            else:
                message = f"{message}; {detail}"
        verified.append(
            ProtectionOutcome(
                outcome=outcome,
                exchange=target.exchange,
                account=target.account,
                account_label=target.account_label,
                native_symbol=target.native_symbol,
                ticket=target.ticket,
                operation=plan.operation,
                price=(format(expected, "f") if expected is not None else "0"),
                message=message,
                verified=(outcome == OUTCOME_CONFIRMED),
                target_identity=target.identity,
                side=target.side,
            )
        )
    return verified
