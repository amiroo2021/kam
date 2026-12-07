"""Compact, read-only Telegram views for the /trade Summative Report.

This module has no Telegram or TradeDesk imports.  The wizard supplies the
TradeDesk and persists the report context; portfolio reads are delegated to
``portfolio_report`` which is restricted to balance and positions_orders.
"""
from __future__ import annotations

from decimal import Decimal

import logging
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from . import portfolio_report as portfolio
from . import summative_protection as protection
from . import summative_protection_ui as summative_protection_ui

logger = logging.getLogger(__name__)

_PAGE_SIZE = 6
_NET_PAGE_SIZE = 6

#: Telegram caps a message at 4096 UTF-16 code units.  The report view is
#: edited in place, so an over-long edit would be rejected outright.  Keep a
#: safety margin for markdown escaping and wrapping.
_DETAIL_MESSAGE_LIMIT = 3800


@dataclass(frozen=True)
class ReportView:
    text: str
    buttons: List[List[Dict[str, str]]]


# ---------------------------------------------------------------------------
# Progress reporting
#
# The wizard is transport-agnostic; ``summative_report_ui`` is too.  Neither
# module imports Telegram or any transport client.  Progress is reported by
# pushing small payloads into ``state.report['progress']`` and emitting
# :func:`summative_report_ui.progress_text` strings that the transport can
# render via its existing message-edit helper.
#
# Three pieces:
#
# 1. ``ProgressSink`` — a callback interface.  Adapters (e.g. the Telegram
#    adapter) install one in ``state.report['progress_sink']`` so the
#    report layer can emit updates without knowing the transport.
# 2. ``ProgressCollector`` — a default in-memory sink that captures every
#    emitted frame; tests use this so progress is exercised end-to-end
#    without standing up a Telegram adapter.
# 3. ``push_progress`` / ``finalize_progress`` — the helpers called inside
#    ``portfolio_report.collect_portfolio_snapshot``.  They push through the
#    installed sink (if any) and always record the last frame on the state
#    so the next view can render the latest status.
# ---------------------------------------------------------------------------

ProgressFrame = Dict[str, Any]


class ProgressCollector:
    """Default sink — records every progress frame in order.

    Adapters that don't care about progress can simply do nothing; the
    wizard still completes.  Tests assert on the captured frames.
    """

    def __init__(self) -> None:
        self.frames: List[ProgressFrame] = []

    def __call__(self, frame: ProgressFrame) -> None:
        self.frames.append(dict(frame))


def _update_progress(
    state: Any,
    *,
    label: str,
    done: int,
    total: int,
    current: Optional[str],
) -> None:
    state.report["progress_total"] = max(
        int(state.report.get("progress_total") or 0), int(total)
    )
    push_progress(state, label=label, done=done, total=total, current=current)


def install_progress_sink(state: Any, sink: Any) -> ProgressCollector:
    """Install a progress sink on ``state.report`` for the next fetch.

    Returns the collector that ends up recording all frames.  Pass
    ``sink=None`` to install a fresh :class:`ProgressCollector` and let
    the caller fetch its frames later.
    """
    if sink is None:
        sink = ProgressCollector()
    state.report["progress_sink"] = sink
    state.report["progress_last"] = None
    state.report.setdefault("progress_history", [])
    return sink  # type: ignore[return-value]


def push_progress(
    state: Any,
    *,
    label: str,
    done: int,
    total: int,
    current: Optional[str] = None,
) -> Optional[ProgressFrame]:
    """Push a progress frame through the installed sink (if any).

    Always updates ``state.report['progress_last']`` so the next view
    render can surface the latest status even if no sink was installed.
    Returns the rendered frame (for adapters that want to render inline).
    """
    safe_total = max(0, int(total))
    safe_done = max(0, int(done))
    pct = 0.0 if safe_total <= 0 else min(100.0, (safe_done * 100.0) / safe_total)
    frame: ProgressFrame = {
        "label": label,
        "pct": pct,
        "done": safe_done,
        "total": safe_total,
        "current": current,
        "text": progress_text(label, pct, done=safe_done, total=safe_total, current=current),
    }
    state.report["progress_last"] = frame
    history = state.report.setdefault("progress_history", [])
    history.append(frame)
    sink = state.report.get("progress_sink")
    if sink is not None:
        try:
            sink(frame)
        except Exception:  # noqa: BLE001
            # A buggy sink must never break a fetch.
            logger.exception("summative progress sink raised")
    return frame


def begin_finalizing(state: Any) -> None:
    """Flip the installed sink to FINALIZING.  No further edits go out.

    Idempotent.  After this point the sink's ``__call__`` returns without
    calling ``editMessageText`` so a delayed progress edit cannot overwrite
    the dashboard render.
    """
    sink = state.report.get("progress_sink") if isinstance(state.report, dict) else None
    begin = getattr(sink, "begin_finalizing", None)
    if callable(begin):
        try:
            begin()
        except Exception:  # noqa: BLE001
            logger.exception("summative progress sink begin_finalizing raised")
    state.report["progress_finalized"] = True


def complete_progress(state: Any) -> None:
    """Mark the installed sink COMPLETED.  Idempotent."""
    sink = state.report.get("progress_sink") if isinstance(state.report, dict) else None
    complete = getattr(sink, "complete", None)
    if callable(complete):
        try:
            complete()
        except Exception:  # noqa: BLE001
            logger.exception("summative progress sink complete raised")
    state.report["progress_completed"] = True


def finalize_progress(state: Any, *, label: str = "Fetch complete") -> ProgressFrame:
    """Emit a final 100% progress frame and return it.

    Uses the most recent emitted frame's ``done``/``total`` when available;
    falls back to the ``total_targets`` hint when no frames were emitted
    (e.g. an exchange with zero accounts).
    """
    last = state.report.get("progress_last") or {}
    done = int(last.get("done") or 0)
    total = int(last.get("total") or state.report.get("progress_total") or done)
    if total <= 0:
        total = max(total, done)
    if total <= 0:
        total = 1
    frame = push_progress(state, label=label, done=total, total=total)
    if frame is None:
        frame = {
            "label": label,
            "pct": 100.0,
            "done": total,
            "total": total,
            "text": progress_text(label, 100.0, done=total, total=total),
        }
    return frame


def last_progress(state: Any) -> Optional[ProgressFrame]:
    return state.report.get("progress_last")


def _b(text: str, callback_data: str) -> Dict[str, str]:
    return {"text": text, "callback_data": callback_data}


class _InFlightFetch:
    """One shared snapshot fetch that concurrent refreshes can wait on."""

    __slots__ = ("event", "snapshot", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.snapshot: Any = None
        self.error: Optional[BaseException] = None

    def resolve(self, snapshot: Any) -> None:
        self.snapshot = snapshot
        self.event.set()

    def reject(self, error: BaseException) -> None:
        self.error = error
        self.event.set()

    def wait(self, timeout: Optional[float] = None) -> Any:
        if not self.event.wait(timeout):
            raise TimeoutError("Timed out waiting for an in-progress report refresh.")
        if self.error is not None:
            raise self.error
        return self.snapshot


# Keyed by a weak reference to the TradeDesk so entries disappear with the desk
# instead of pinning it forever.  ``id()`` alone is unsafe: CPython reuses ids
# once an object is freed, which could hand one desk another desk's in-flight
# fetch.  The referent identity check below makes a stale id collision
# impossible rather than merely unlikely.
_REFRESH_LOCK = threading.Lock()
_INFLIGHT: "weakref.WeakKeyDictionary[Any, _InFlightFetch]" = weakref.WeakKeyDictionary()


def _in_flight_for(desk: Any) -> Optional[_InFlightFetch]:
    try:
        return _INFLIGHT.get(desk)
    except TypeError:
        # Not weak-referenceable; fall back to no coordination rather than
        # keying on something that can collide.
        return None


def _shared_snapshot(desk: Any, produce: Any) -> Any:
    """Return the snapshot for ``desk``, sharing one fetch across callers.

    The first caller runs ``produce``; concurrent callers block on the shared
    event and receive that same result — or that same exception.  The registry
    lock is only ever held for dict access, never across the network call.
    """
    existing = _in_flight_for(desk)
    if existing is not None:
        return existing.wait()

    entry = _InFlightFetch()
    try:
        with _REFRESH_LOCK:
            # Re-check under the lock: another thread may have registered
            # between our lookup and here.  Losing that race is correct and
            # cheaper than duplicating the whole fan-out.
            if desk in _INFLIGHT:
                leader = _INFLIGHT[desk]
            else:
                _INFLIGHT[desk] = entry
                leader = entry
    except TypeError:
        leader = entry  # uncoordinated, but still correct

    if leader is not entry:
        return leader.wait()

    try:
        snapshot = produce()
    except BaseException as exc:  # noqa: BLE001
        entry.reject(exc)
        raise
    else:
        entry.resolve(snapshot)
        return snapshot
    finally:
        # Remove the in-flight entry whatever happened, so a later refresh
        # starts fresh instead of replaying a completed or failed result.
        # Cleanup must never mask the real outcome: if the registry cannot be
        # updated, the caller's snapshot (or the original error) still wins,
        # otherwise an internal bookkeeping fault would discard a good fetch.
        try:
            with _REFRESH_LOCK:
                if _INFLIGHT.get(desk) is entry:
                    del _INFLIGHT[desk]
        except Exception:  # noqa: BLE001
            try:
                with _REFRESH_LOCK:
                    _INFLIGHT.pop(desk, None)
            except Exception:  # noqa: BLE001
                pass


def _report_snapshot(desk: Any, state: Any, *, refresh: bool = False) -> Any:
    snap = state.report.get("snapshot")
    if refresh or snap is None:
        # Install a default in-memory sink before the fetch so every
        # exchange/account emits a frame the next view can render.  Callers
        # (e.g. the Telegram adapter) can replace this with its own sink
        # by writing ``state.report['progress_sink']`` immediately before
        # invoking ``handle``.
        if state.report.get("progress_sink") is None:
            install_progress_sink(state, None)

        def _produce() -> Any:
            progress_state = state
            return portfolio.collect_portfolio_snapshot(
                desk,
                progress=lambda done, total, current=None: _update_progress(
                    progress_state,
                    label="Fetching positions",
                    done=done,
                    total=total,
                    current=current,
                ),
            )

        # Concurrent refreshes share one fan-out.  Each caller still owns its
        # own `state`, so progress frames and page state stay per-user; only
        # the read-only snapshot object is shared, and `filtered()` returns a
        # new snapshot rather than mutating it.
        snap = _shared_snapshot(desk, _produce)
        state.report["snapshot"] = snap
        state.report["page"] = 0
        state.report["net_page"] = 0
        finalize_progress(state, label="Fetch complete")
    return snap


def _scope(state: Any, snapshot: Any) -> Any:
    return snapshot.filtered(
        state.report.get("filter_exchange"), state.report.get("filter_account")
    )


def _freshness(snapshot: Any) -> str:
    suffix = " · PARTIAL" if snapshot.positions_incomplete else ""
    return (
        f"Data fetched now · Positions: {snapshot.positions_accounts_ok}/"
        f"{snapshot.positions_accounts_seen} accounts{suffix}"
    )


def progress_bar(pct: float, *, width: int = 10) -> str:
    """Return a Unicode progress bar that fills ``0..100`` over ``width`` slots."""
    safe_width = max(1, int(width))
    clamped = max(0.0, min(100.0, float(pct)))
    filled = int(round((clamped / 100.0) * safe_width))
    filled = max(0, min(safe_width, filled))
    return "[" + ("█" * filled) + ("░" * (safe_width - filled)) + "]"


def progress_text(
    label: str,
    pct: float,
    *,
    done: int,
    total: int,
    current: Optional[str] = None,
) -> str:
    """Render a single-line progress message used for editMessageText updates."""
    line = f"🔄 {label}…\n{progress_bar(pct)} {pct:5.1f}%   ({done}/{total})"
    if current:
        line += f"\nCurrent: {current}"
    return line


def _native_lines(
    lines: List[str],
    label: str,
    units: Dict[str, Any],
    *,
    signed: bool = False,
    suffix_unit: bool = False,
) -> None:
    """Render one metric per currency without ever combining currencies.

    ``suffix_unit=True`` emits a single label followed by ``value unit`` per
    line — used by the main dashboard, where repeating the label as both a
    bracketed prefix and a suffix is redundant noise.  Detail views keep the
    bracketed form because each line stands alone and must name its unit
    unambiguously.
    """
    if not units:
        lines.append(f"{label}: —")
        return
    for unit, amount in sorted(units.items()):
        value = portfolio.format_money(amount, signed=signed)
        if suffix_unit:
            lines.append(f"{label} {value} {unit}")
        else:
            lines.append(f"{label} ({unit}): {value} {unit}")


def _coverage_section(snapshot: Any) -> Tuple[List[str], List[str]]:
    """Build the coverage-diagnostics section.

    Returns ``(header, body)``.  The body holds EVERY failed, excluded or
    unavailable account with its reason — there is no truncation and no
    "…and N more" line.  The shared paginator spreads the body across
    pages when it does not fit.
    """
    header: List[str] = []
    body: List[str] = []
    if not snapshot.positions_incomplete:
        return header, body
    failures = list(snapshot.position_failures or [])
    header.append(
        "Positions coverage is PARTIAL; unavailable accounts are excluded, not zeroed."
    )
    header.append(f"Excluded position accounts: {len(failures)} total")
    for account in failures:
        reason = next(
            (item.split(": ", 1)[-1] for item in account.errors if "positions" in item),
            "positions unavailable",
        )
        body.append(f"• {account.exchange}/{account.account_label}: {reason}")
    return header, body


def _coverage_lines(lines: List[str], snapshot: Any) -> None:
    """Append the coverage section inline (no pagination).

    Retained for the screens whose own body is already paginated by
    ``_paginate_lines``; ``_coverage_section`` is the paginating variant.
    """
    header, body = _coverage_section(snapshot)
    lines.extend(header)
    lines.extend(body)


def _standard_nav(*, back: str = "sr:m", show_home: bool = True) -> List[Dict[str, str]]:
    if show_home:
        return [_b("◀ Back", back), _b("🏠 Home", "sr:h"), _b("🔄 Refresh", "sr:refresh")]
    return [_b("◀ Back", back), _b("🔄 Refresh", "sr:refresh")]


def _footer(
    *,
    back: str = "sr:m",
    refresh: bool = True,
    extra: Optional[List[List[Dict[str, str]]]] = None,
) -> List[List[Dict[str, str]]]:
    rows: List[List[Dict[str, str]]] = []
    if extra:
        rows.extend(extra)
    if refresh:
        rows.append(_standard_nav(back=back))
    else:
        rows.append([_b("◀ Back", back), _b("🏠 Home", "sr:h")])
    return rows


def _view_settings(state: Any) -> Dict[str, Any]:
    settings = state.report.get("settings")
    if not isinstance(settings, dict):
        settings = {
            "net_filter": "all",   # all | long | short
            "net_sort": "gross",   # gross | net | pnl
            "page_size": _NET_PAGE_SIZE,
        }
        state.report["settings"] = settings
    return settings


def _format_pnl_units(units: Dict[str, Any]) -> str:
    if not units:
        return "—"
    pieces = [
        f"{portfolio.format_money(amount, signed=True)} {unit}"
        for unit, amount in sorted(units.items())
    ]
    return "; ".join(pieces)


def _format_qty(value: Any) -> str:
    """Compact quantity: thousands separators, adaptive decimal places.

    Large amounts (thousands of tokens) read better with two decimals; small
    amounts need more, and a quantity that is not a round number keeps enough
    precision to be verifiable against the underlying positions.
    """
    if value is None:
        return "—"
    try:
        d = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return str(value)
    d = d.copy_abs()
    if d >= 1000:
        return f"{d:,.2f}"
    if d >= 1:
        return f"{d:,.4f}".rstrip("0").rstrip(".") or "0"
    return f"{d:,.8f}".rstrip("0").rstrip(".") or "0"


def _format_price(value: Any) -> str:
    """Average entry price, with enough precision for low-priced assets."""
    if value is None:
        return "n/a"
    try:
        d = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return str(value)
    if d >= 1000:
        return f"{d:,.2f}"
    if d >= 1:
        return f"{d:,.4f}".rstrip("0").rstrip(".") or "0"
    return f"{d:,.8f}".rstrip("0").rstrip(".") or "0"


def _format_signed(value: Any) -> str:
    if value is None:
        return "—"
    try:
        q = portfolio._q2(value)
    except Exception:  # noqa: BLE001
        return str(value)
    if q is None:
        return str(value)
    return f"{q:+.2f}" if q >= 0 else f"{q:.2f}"


def _format_abs(value: Any) -> str:
    if value is None:
        return "—"
    try:
        q = portfolio._q2(abs(value))
    except Exception:  # noqa: BLE001
        return str(value)
    if q is None:
        return str(value)
    return f"{q:.2f}"


def _menu(desk: Any, state: Any, *, refresh: bool = False) -> ReportView:
    snap = _report_snapshot(desk, state, refresh=refresh)
    state.report["view"] = "menu"
    scope = _scope(state, snap)
    selected = "All Exchanges"
    if state.report.get("filter_exchange"):
        selected = str(state.report["filter_exchange"])
        if state.report.get("filter_account"):
            selected += f" / {state.report['filter_account']}"

    equity = portfolio.total_equity(scope)
    pnl = portfolio.total_floating_pnl(scope)
    net_rows = portfolio.net_by_instrument(scope)

    net_rows_top = sorted(
        net_rows,
        key=lambda r: (-(r["gross"]), -(abs(r["net"])), r["instrument"]),
    )[:5]

    # Only accounts with a real balance/equity or >=1 confirmed position are
    # counted; empty or failed accounts never inflate these numbers.
    eligible = scope.eligible_accounts
    eligible_dex = scope.eligible_exchanges

    lines: List[str] = [
        "📊 Summative Report",
        "",
        _freshness(scope),
    ]

    lines.append(
        f"Open positions: {len(scope.positions)}"
        f"   Exchanges: {len(eligible_dex)}"
        f"   Accounts: {len(eligible)}"
    )
    lines.append(f"Scope: {selected}")

    if equity["equity_units"]:
        _native_lines(lines, "Equity", equity["equity_units"], signed=False, suffix_unit=True)
    else:
        lines.append("Equity: —")

    if pnl["units"]:
        _native_lines(lines, "uPnL", pnl["units"], signed=True, suffix_unit=True)
    else:
        lines.append("uPnL: —")

    if net_rows_top:
        lines += ["", "Top instruments (BUY/SELL @ VWAP · accounts):"]
        for row in net_rows_top:
            lines.append(f"• {row['display_symbol']} · {row['accounts']} acct")
            for side, icon, amount in (
                ("BUY", "🔵", row.get("long")),
                ("SELL", "🔴", row.get("short")),
            ):
                if not amount:
                    continue
                block = row.get(f"{side.lower()}_vwap") or {}
                vwap = block.get("vwap")
                covered = block.get("covered") or 0
                total = block.get("total") or 0
                price = _format_price(vwap) if vwap is not None else "n/a"
                note = "" if block.get("complete", True) else f" ⚠️{covered}/{total}"
                lines.append(
                    f"  {icon} {side} {_format_qty(amount)} @ {price}{note}"
                )
    else:
        lines.append("")
        lines.append("Top instruments: none")

    # Honest incompleteness notice: a 100% progress bar only means every
    # account was *attempted*, not that every read succeeded.
    if scope.positions_incomplete:
        seen = scope.positions_accounts_seen
        lines += [
            "",
            "⚠️ Position data incomplete",
            f"   Accounts responded: {scope.positions_accounts_ok}/{seen}",
            f"   Accounts fully covered: {scope.positions_accounts_full}/{seen}",
            f"   Accounts unavailable: {scope.positions_accounts_unavailable}",
        ]

    # Partial coverage is not the same as "no positions": these accounts
    # returned data but could not read every sub-source, so their totals are a
    # floor.  Say so explicitly rather than letting a missing dex read as zero.
    partials = scope.partial_accounts
    if partials:
        lines += ["", f"⚠️ Partial venue coverage ({len(partials)} account(s) — totals may be low):"]
        for a in partials:
            for detail in (getattr(a, "partial_detail", None) or ["partial coverage"]):
                lines.append(f"   • {detail}")

    # Open orders are a different question from positions: exposure is still
    # known here, so this is reported on its own and never lowers the
    # position-coverage numbers above.
    orders_partial = scope.orders_partial_accounts
    if orders_partial:
        lines += ["", f"ℹ️ Open-order data incomplete ({len(orders_partial)} account(s) — positions unaffected):"]
        for a in orders_partial:
            for detail in (getattr(a, "orders_partial_detail", None) or ["open orders unavailable"]):
                lines.append(f"   • {detail}")

    buttons: List[List[Dict[str, str]]] = [
        [_b("📈 Net Positions", "sr:n"), _b("🏛 By Exchange", "sr:e")],
        [_b("📊 By Symbol", "sr:p"), _b("⚠️ Risks", "sr:r")],
        [_b("⚡ Actions", "sr:a"), _b("🔍 Filter", "sr:f")],
        [_b("🔄 Refresh", "sr:refresh"), _b("⚙️ Settings", "sr:s")],
        [_b("◀ Back", "back"), _b("🏠 Home", "sr:h"), _b("✕ Exit", "exit")],
    ]
    return ReportView("\n".join(lines), buttons)


def _net_positions_view(desk: Any, state: Any, *, refresh: bool = False) -> ReportView:
    snapshot = _scope(state, _report_snapshot(desk, state, refresh=refresh))
    state.report["view"] = "net_positions"
    settings = _view_settings(state)
    rows = portfolio.net_by_instrument(snapshot)

    filter_kind = settings.get("net_filter", "all")
    if filter_kind == "long":
        rows = [r for r in rows if r["net"] > 0]
    elif filter_kind == "short":
        rows = [r for r in rows if r["net"] < 0]

    sort_kind = settings.get("net_sort", "gross")
    if sort_kind == "gross":
        rows.sort(key=lambda r: (-r["gross"], r["instrument"]))
    elif sort_kind == "net":
        rows.sort(key=lambda r: (abs(r["net"]), r["instrument"]))
    elif sort_kind == "pnl":
        def _pnl_key(r: Dict[str, Any]) -> Any:
            values = list(r["pnl_units"].values())
            return -max((abs(v) for v in values), default=portfolio.Decimal("0"))
        rows.sort(key=_pnl_key)

    state.report["net_rows"] = rows
    page = max(0, int(state.report.get("net_page", 0)))
    page_size = max(1, int(settings.get("page_size", _NET_PAGE_SIZE)))
    page_count = max(1, (len(rows) + page_size - 1) // page_size)
    page = min(page, page_count - 1)
    state.report["net_page"] = page
    begin = page * page_size
    visible = rows[begin : begin + page_size]

    lines = [
        "📈 Net Positions",
        "",
        _freshness(snapshot),
        f"Sort: {sort_kind}   Filter: {filter_kind}",
        "size (qty), not USD notional — multiplier/inverse contract metadata is not available.",
        "",
    ]
    if not visible:
        lines.append("No open positions.")
    for row in visible:
        pnl_text = _format_pnl_units(row["pnl_units"])
        lines.append(
            f"{row['display_symbol']}    "
            f"net {_format_signed(row['net'])}   "
            f"gross {_format_abs(row['gross'])}   "
            f"uPnL {pnl_text}   "
            f"({row['accounts']} acct)"
        )
    cov_header, cov_body = _coverage_section(snapshot)

    buttons: List[List[Dict[str, str]]] = [
        [_b("Long only", "sr:long"), _b("Short only", "sr:short")],
        [
            _b("Sort Net", "sr:snet"),
            _b("Sort Gross", "sr:sgross"),
            _b("Sort PnL", "sr:spnl"),
        ],
    ]
    for index, row in enumerate(visible, begin):
        buttons.append([_b(f"{row['display_symbol']} details", f"sr:nd:{index}")])
    if page_count > 1:
        nav: List[Dict[str, str]] = []
        if page > 0:
            nav.append(_b("◀ Prev", "sr:np"))
        nav.append(_b(f"{page + 1}/{page_count}", "sr:n"))
        if page + 1 < page_count:
            nav.append(_b("Next ▶", "sr:nn"))
        buttons.append(nav)
    if cov_body:
        # The coverage list is paginated independently of the instrument rows.
        cov_pages = _paginate_lines(cov_header, cov_body, [])
        cov_page = max(0, int(state.report.get("net_coverage_page", 0)))
        cov_page = min(cov_page, len(cov_pages) - 1)
        state.report["net_coverage_page"] = cov_page
        lines = lines + [""] + _enforce_message_limit(list(cov_pages[cov_page]))
        if len(cov_pages) > 1:
            cov_nav: List[Dict[str, str]] = []
            if cov_page > 0:
                cov_nav.append(_b("◀ Prev", "sr:ncp"))
            cov_nav.append(_b(f"{cov_page + 1}/{len(cov_pages)}", "sr:ncpage"))
            if cov_page + 1 < len(cov_pages):
                cov_nav.append(_b("Next ▶", "sr:ncn"))
            buttons.append(cov_nav)
    buttons.append(_standard_nav(back="sr:m"))
    return ReportView("\n".join(lines), buttons)


def _position_line(pos: Any) -> str:
    """Render one contributing position with every required field.

    Exchange, account, native symbol, direction, size and floating PnL with
    its currency unit.  The native symbol is shown when the venue reported
    one; the display symbol is always shown so the row stays readable.
    """
    pnl_str = (
        f"{portfolio.format_money(pos.pnl, signed=True)} {pos.pnl_unit}"
        if pos.pnl is not None
        else "—"
    )
    size_str = format(pos.size, "f") if pos.size is not None else "—"
    native = str(pos.exchange_instrument or "").strip()
    symbol = native or str(pos.symbol or "").strip()
    if native and native != str(pos.symbol or "").strip():
        symbol = f"{pos.symbol} ({native})"
    return (
        f"• {pos.exchange}/{pos.account_label}: {symbol} {pos.side} "
        f"size {size_str} · PnL {pnl_str}"
    )


def _paginate_lines(
    header: List[str],
    body: List[str],
    footer: List[str],
    *,
    limit: int = _DETAIL_MESSAGE_LIMIT,
) -> List[List[str]]:
    """Split header + body + footer into pages that fit Telegram's limit.

    The body is never truncated: every entry is placed on exactly one page.
    The header and footer are repeated on every page so each page stays
    self-describing.

    The budget is measured in CHARACTERS (Telegram counts UTF-16 code
    units), not lines.  A single position row can be long, so a line count
    would let a page overshoot the cap.
    """
    if not body:
        return [header + footer]

    pages: List[List[str]] = []
    for start, end in _paginate_ranges(header, body, footer, limit=limit):
        pages.append(header + list(body[start:end]) + footer)
    return pages or [header + footer]


def _paginate_ranges(
    header: List[str],
    body: List[str],
    footer: List[str],
    *,
    limit: int = _DETAIL_MESSAGE_LIMIT,
) -> List[Tuple[int, int]]:
    """Split ``body`` into page ranges that fit Telegram's limit.

    Returns a list of ``(start, end)`` index pairs into ``body``.  The body
    is never truncated: every entry lands on exactly one page.

    This is the shared pagination primitive.  :func:`_paginate_lines` uses
    it to build message pages; a screen that needs one button per entry
    uses it to know which entries belong to the current page.
    """
    if not body:
        return []

    def _chars(lines: List[str]) -> int:
        # Every line is joined with "\n", so the count includes the
        # separators between the lines.
        return sum(len(str(line)) for line in lines) + max(0, len(lines) - 1)

    ranges: List[Tuple[int, int]] = []
    start = 0
    current: List[str] = []
    overhead = _chars(header) + _chars(footer) + 2  # +2 for the joining newlines
    for index, entry in enumerate(body):
        candidate = current + [entry]
        if current and overhead + _chars(candidate) > limit:
            ranges.append((start, index))
            start = index
            current = [entry]
        else:
            current = candidate
    ranges.append((start, len(body)))
    return ranges


def _enforce_message_limit(lines: List[str], limit: int = _DETAIL_MESSAGE_LIMIT) -> List[str]:
    """Guarantee a page never exceeds the message limit.

    Pagination already keeps every page within the budget, but a single
    pathological entry (e.g. an absurdly long native symbol) can exceed it
    on its own.  Such an entry is shortened rather than dropped, because the
    requirement is that no position is ever omitted.
    """
    def _chars(items: List[str]) -> int:
        return sum(len(str(item)) for item in items) + max(0, len(items) - 1)

    if _chars(lines) <= limit:
        return lines
    out: List[str] = []
    budget = limit
    for item in lines:
        text = str(item)
        if len(text) > budget:
            # Keep as much of the row as fits, marking that it was shortened.
            keep = max(0, budget - 1)
            text = text[:keep] + "…"
            budget = 0
        else:
            budget -= len(text) + 1
        out.append(text)
    return out

def _paginated_view(
    state: Any,
    *,
    header: List[str],
    body: List[str],
    footer: List[str],
    page_key: str,
    prev_cb: str,
    next_cb: str,
    indicator_cb: str,
    back: str,
    refresh: bool = True,
    extra: Optional[List[List[Dict[str, str]]]] = None,
) -> ReportView:
    """Render a section that may need more than one Telegram message.

    The body is never truncated: every entry lands on exactly one page.
    The header and footer are repeated on every page so each page stays
    self-describing, and the item count is part of the header.

    ``page_key`` names the counter in ``state.report`` so the Prev/Next
    buttons can rebuild this exact screen from the cached snapshot — no new
    exchange query is issued while paging.
    """
    pages = _paginate_lines(header, body, footer)
    page = max(0, int(state.report.get(page_key, 0)))
    page = min(page, len(pages) - 1)
    state.report[page_key] = page
    lines = _enforce_message_limit(list(pages[page]))

    # The caller-supplied action rows come FIRST (they belong to the screen),
    # then the pagination row, then the standard navigation.  That keeps the
    # button order identical to the pre-pagination screens.
    nav_extra: List[List[Dict[str, str]]] = []
    if extra:
        nav_extra.extend(extra)
    if len(pages) > 1:
        nav: List[Dict[str, str]] = []
        if page > 0:
            nav.append(_b("◀ Prev", prev_cb))
        nav.append(_b(f"{page + 1}/{len(pages)}", indicator_cb))
        if page + 1 < len(pages):
            nav.append(_b("Next ▶", next_cb))
        nav_extra.append(nav)
    return ReportView("\n".join(lines), _footer(back=back, refresh=refresh, extra=nav_extra))


def _net_position_detail(state: Any, index_text: str) -> ReportView:
    rows = state.report.get("net_rows") or []
    try:
        row = rows[int(index_text)]
    except (ValueError, IndexError, TypeError):
        return _net_positions_view(None, state)
    instrument = row["instrument"]
    pnl_text = _format_pnl_units(row["pnl_units"])

    lines = [
        f"📈 {row['display_symbol']}",
        "",
        f"net   {_format_signed(row['net'])}",
        f"gross {_format_abs(row['gross'])}   (size qty)",
        f"uPnL  {pnl_text}   ({row['accounts']} acct)",
        "",
    ]

    snapshot = state.report.get("snapshot")
    contributors: List[Any] = []
    if snapshot is not None:
        scoped = _scope(state, snapshot)
        for pos in scoped.positions:
            if pos.instrument_key != instrument:
                continue
            contributors.append(pos)

    # Sort by exchange, then account, so the order is stable and predictable
    # across pages.  Ties fall back to the native symbol and side.
    contributors.sort(
        key=lambda p: (
            str(p.exchange or "").lower(),
            str(p.account_label or "").lower(),
            str(p.exchange_instrument or ""),
            str(p.side or ""),
        )
    )

    if not contributors:
        lines.append("No contributing positions cached.")

    header: List[str] = list(lines)
    body: List[str] = []
    if contributors:
        # The count belongs to the HEADER so every page states the full
        # total, not just page 1.
        header.append(f"Open positions: {len(contributors)} total")
        header.append("")
        for pos in contributors:
            body.append(_position_line(pos))

    footer: List[str] = [
        "",
        "Protection:",
    ]

    # Remember the instrument so the protection flow targets exactly this one.
    state.report[summative_protection_ui.INSTRUMENT_KEY] = instrument

    # Paginate against the cached snapshot — no new fetch per page.
    # The instrument index is remembered so the Prev/Next buttons can rebuild
    # this exact screen from the cached report state.
    state.report["detail_index"] = str(index_text)
    actions: List[List[Dict[str, str]]] = [
        [
            _b("Set TP", "sr:atp"),
            _b("Set SL", "sr:asl"),
        ],
        [
            _b("Remove TP", "sr:rtp"),
            _b("Remove SL", "sr:rsl"),
        ],
        [
            _b("Close 50%", "sr:c50"),
            _b("Close 100%", "sr:c100"),
        ],
    ]
    return _paginated_view(
        state,
        header=header,
        body=body,
        footer=footer,
        page_key="detail_page",
        prev_cb="sr:dp",
        next_cb="sr:dn",
        indicator_cb="sr:dpage",
        back="sr:n",
        extra=actions,
    )


def _protection_picker_view(state: Any) -> ReportView:
    """The instrument + direction picker, paginated.

    The picker reuses the SHARED pagination mechanism.  One line and one
    button per instrument/direction combination; the header carries the
    total count so every page states it; Prev/Next rebuild the page from
    the cached snapshot without issuing a new exchange query.
    """
    state.report["view"] = "protection_picker"
    entries = summative_protection_ui.instrument_direction_entries(state)

    header: List[str] = [
        "🛡 Set TP and SL",
        "",
        "Select an instrument and direction to manage.",
        "",
        "Every position of the chosen direction is included; the opposite",
        "direction is never modified.",
        "",
        f"Instrument / direction combinations: {len(entries)} total",
        "",
    ]

    body: List[str] = []
    for entry in entries:
        side = entry["side"]
        icon = summative_protection_ui._direction_icon(side)
        direction_text = protection.position_side_label(side)
        volume = (
            summative_protection_ui._fmt_qty(entry["volume"])
            if entry["volume_any"] else "—"
        )
        body.append(
            f"{icon} {entry['instrument_key']}  ·  {direction_text}"
            f"  ·  qty {volume}"
            f"  ·  {len(entry['accounts'])} acct"
            f"  ·  {entry['positions']} pos"
        )

    footer: List[str] = [
        "",
        "Blue = BUY (long)   ·   Red = SELL (short)",
    ]

    ranges = _paginate_ranges(header, body, footer)
    page = max(0, int(state.report.get("picker_page", 0)))
    page = min(page, len(ranges) - 1) if ranges else 0
    state.report["picker_page"] = page
    start, end = ranges[page] if ranges else (0, 0)

    # One button per entry on this page, in the same order as the text.
    rows: List[List[Dict[str, str]]] = []
    for offset in range(start, end):
        entry = entries[offset]
        icon = summative_protection_ui._direction_icon(entry["side"])
        label = f"{icon} {entry['instrument_key']}  ({entry['positions']} pos)"
        rows.append([_b(label, f"{summative_protection_ui.PROT_PREFIX}:pick:{offset}")])

    if len(ranges) > 1:
        nav: List[Dict[str, str]] = []
        if page > 0:
            nav.append(_b("◀ Prev", "sr:atlp"))
        nav.append(_b(f"{page + 1}/{len(ranges)}", "sr:atlpage"))
        if page + 1 < len(ranges):
            nav.append(_b("Next ▶", "sr:atln"))
        rows.append(nav)

    rows.append(_standard_nav(back="sr:a"))
    lines = _enforce_message_limit(header + body[start:end] + footer)
    return ReportView("\n".join(lines), rows)


def _actions_menu(desk: Any, state: Any) -> ReportView:
    state.report["view"] = "actions"
    snapshot = _scope(state, _report_snapshot(desk, state))
    lines = [
        "⚡ Actions",
        "",
        _freshness(snapshot),
        "",
        "Bulk future operations — read-only stubs.",
        "Manage protection across every exchange and account, or open a",
        "read-only stub for a future operation.",
        "",
        "🛡️ Set TP and SL — manage Take Profit and Stop Loss for every",
        "instrument and direction that has open positions.",
        "",
        "The buttons below are READ-ONLY STUBS.  They do NOT submit, cancel,",
        "transfer, or modify accounts:",
        "• Close all positions on a symbol across all exchanges",
        "• Close all positions on an exchange",
        "• Cancel all open orders on an exchange",
        "",
        "Every action requires an explicit confirmation step before submitting.",
    ]
    buttons: List[List[Dict[str, str]]] = [
        [_b("🛡️ Set TP and SL", "sr:atsl")],
        [_b("Close symbol — choose", "sr:asym")],
        [_b("Close exchange — choose", "sr:aex")],
        [_b("Cancel all orders — confirm", "sr:acancel")],
    ]
    buttons.append(_standard_nav(back="sr:m"))
    return ReportView("\n".join(lines), buttons)


def _settings_menu(desk: Any, state: Any) -> ReportView:
    state.report["view"] = "settings"
    snapshot = _scope(state, _report_snapshot(desk, state))
    settings = _view_settings(state)
    lines = [
        "⚙️ Settings",
        "",
        _freshness(snapshot),
        "",
        f"Default Net sort: {settings.get('net_sort', 'gross')}",
        f"Default Net filter: {settings.get('net_filter', 'all')}",
        f"Page size: {settings.get('page_size', _NET_PAGE_SIZE)}",
        "",
        "Settings are read-only here; persist them via the wizard config.",
    ]
    buttons: List[List[Dict[str, str]]] = [
        [_b("Sort default: Gross", "sr:sgross")],
        [_b("Sort default: Net", "sr:snet")],
        [_b("Sort default: PnL", "sr:spnl")],
    ]
    buttons.append(_standard_nav(back="sr:m"))
    return ReportView("\n".join(lines), buttons)


def _home(desk: Any, state: Any) -> ReportView:
    return _menu(desk, state, refresh=False)


def _filter_exchanges(desk: Any, state: Any) -> ReportView:
    snapshot = _report_snapshot(desk, state)
    exchanges = portfolio.list_exchanges(snapshot)
    state.report["filter_exchanges"] = exchanges
    lines = ["🔎 Filter Exchange / Account", "", "All Exchanges → Exchange → Account → Open Positions"]
    buttons: List[List[Dict[str, str]]] = [[_b("All Exchanges", "sr:all")]]
    for index, exchange in enumerate(exchanges):
        buttons.append([_b(exchange, f"sr:fx:{index}")])
    buttons.append(_standard_nav(back="sr:m"))
    return ReportView("\n".join(lines), buttons)


def _filter_accounts(desk: Any, state: Any) -> ReportView:
    snapshot = _report_snapshot(desk, state)
    exchange = state.report.get("filter_exchange")
    accounts = portfolio.accounts_for_exchange(snapshot, exchange)
    state.report["filter_accounts"] = accounts
    lines = [f"🔎 {exchange}", "", "Select an account:"]
    buttons: List[List[Dict[str, str]]] = [[_b("All accounts", "sr:allx")]]
    for index, account in enumerate(accounts):
        buttons.append([_b(account.account_label, f"sr:fa:{index}")])
    buttons.append(_standard_nav(back="sr:f"))
    return ReportView("\n".join(lines), buttons)


def _account_by_key(state: Any) -> Any:
    """Resolve the account currently shown by the account-detail screen.

    The account lives in one of the cached account lists, depending on how
    the user navigated there.  Pagination routes need it back so they can
    rebuild the same screen from the cached snapshot.
    """
    exchange = state.report.get("filter_exchange")
    account_name = state.report.get("filter_account")
    for key in ("filter_accounts", "exchange_accounts"):
        for account in state.report.get(key) or []:
            if not exchange or not account_name:
                continue
            if (
                getattr(account, "exchange", None) == exchange
                and getattr(account, "account", None) == account_name
            ):
                return account
    for key in ("filter_accounts", "exchange_accounts"):
        accounts = state.report.get(key) or []
        if accounts:
            return accounts[0]
    return None


def _account_detail(desk: Any, state: Any, account: Any) -> ReportView:
    if account is None:
        return _filter_accounts(desk, state)
    snapshot = _report_snapshot(desk, state)
    state.report["filter_exchange"] = account.exchange
    state.report["filter_account"] = account.account
    scoped = _scope(state, snapshot)
    pnl = portfolio.total_floating_pnl(scoped)
    equity = portfolio.total_equity(scoped)
    lines = [f"💼 {account.exchange} / {account.account_label}", "", _freshness(scoped)]
    lines.append("Floating PnL (unconverted):")
    _native_lines(lines, "  PnL", pnl["units"], signed=True)
    for unit, value in sorted(equity["equity_units"].items()):
        lines.append(f"Equity ({unit}): {portfolio.format_money(value)} {unit}")
    for unit, value in sorted(equity["margin_units"].items()):
        lines.append(f"Margin used ({unit}): {portfolio.format_money(value)} {unit}")
    header: List[str] = [
        f"💼 {account.exchange} / {account.account_label}",
        "",
        _freshness(scoped),
        "",
        "Floating PnL (unconverted):",
    ]
    _native_lines(header, "  PnL", pnl["units"], signed=True)
    for unit, value in sorted(equity["equity_units"].items()):
        header.append(f"Equity ({unit}): {portfolio.format_money(value)} {unit}")
    for unit, value in sorted(equity["margin_units"].items()):
        header.append(f"Margin used ({unit}): {portfolio.format_money(value)} {unit}")

    # EVERY open position for this account is listed — never a truncated
    # subset.  The count is part of the header so it shows on every page.
    positions = list(scoped.positions or [])
    header.append("")
    header.append(f"Open positions: {len(positions)} total")
    body: List[str] = []
    if not positions:
        body.append("• None")
    for pos in positions:
        pnl_text = (
            f"{portfolio.format_money(pos.pnl, signed=True)} {pos.pnl_unit}"
            if pos.pnl is not None
            else "—"
        )
        body.append(
            f"• {pos.symbol} {pos.side} size "
            f"{format(pos.size, 'f') if pos.size is not None else '—'} · PnL {pnl_text}"
        )
    return _paginated_view(
        state,
        header=header,
        body=body,
        footer=[],
        page_key="account_detail_page",
        prev_cb="sr:adp",
        next_cb="sr:adn",
        indicator_cb="sr:adpage",
        back="sr:f",
    )


def _exchange_accounts(desk: Any, state: Any, exchange: str) -> ReportView:
    snapshot = _report_snapshot(desk, state)
    accounts = portfolio.accounts_for_exchange(snapshot, exchange)
    state.report["exchange_accounts"] = accounts
    lines = [f"🏦 {exchange} Accounts", "", _freshness(snapshot)]
    buttons: List[List[Dict[str, str]]] = []
    for index, account in enumerate(accounts):
        account_units: Dict[str, Any] = {}
        for position in account.positions:
            if position.pnl is not None:
                account_units[position.pnl_unit] = account_units.get(position.pnl_unit, 0) + position.pnl
        pnl = "; ".join(f"{portfolio.format_money(amount, signed=True)} {unit}" for unit, amount in sorted(account_units.items())) or "unavailable"
        lines.append(f"• {account.account_label}: {pnl}")
        buttons.append([_b(account.account_label, f"sr:ea:{index}")])
    if not accounts:
        lines.append("No accounts available.")
    buttons.append(_standard_nav(back="sr:e"))
    return ReportView("\n".join(lines), buttons)


def _risk(desk: Any, state: Any) -> ReportView:
    snapshot = _scope(state, _report_snapshot(desk, state))
    state.report["view"] = "risk"
    info = portfolio.risk_and_exposure(snapshot)
    lines = ["⚠️ Risk & Exposure", "", _freshness(snapshot), ""]
    lines.append("Gross Long Notional: N/A")
    lines.append("Gross Short Notional: N/A")
    if info["margin_units"]:
        for unit, amount in sorted(info["margin_units"].items()):
            lines.append(f"Margin in Use ({unit}): {portfolio.format_money(amount)} {unit}")
    else:
        lines.append("Margin in Use: unavailable")
    if info["leverage"] is not None:
        lines.append(f"Effective portfolio leverage: {info['leverage']:.2f}x")
    else:
        lines.append("Effective portfolio leverage: unavailable")
    if info["leverage_note"]:
        lines.append(f"({info['leverage_note']})")
    net_rows = info["net_by_instrument"]
    losers = info["largest_losers"]
    elevated = info["elevated_margin"]
    lines += ["", f"Net exposure by instrument: {len(net_rows)} total"]
    body: List[str] = []
    for row in net_rows:
        value = "N/A" if not row["notional_any"] else portfolio.format_money(row["net_notional"], signed=True)
        body.append(f"• {row['instrument']}: net size {format(row['net_size'], 'f')} · net notional {value}")
    if not net_rows:
        body.append("• No open positions.")
    if losers:
        lines += ["", f"Largest losing open positions: {len(losers)} total"]
        for pos in losers:
            body.append(f"• {pos.exchange}/{pos.account_label} {pos.symbol} {pos.side}: {portfolio.format_money(pos.pnl, signed=True)} {pos.pnl_unit}")
    if elevated:
        lines += ["", f"Elevated margin utilization (≥70%): {len(elevated)} total"]
        for row in elevated:
            body.append(f"• {row['exchange']}/{row['account_label']}: {row['utilization']:.1%}")
    lines += ["", "Liquidation prices: unavailable in the current canonical agent contract.", info["notional_note"]]
    if info["incomplete"]:
        lines.append("Warning: unavailable accounts make this risk view incomplete.")
    return _paginated_view(
        state,
        header=lines,
        body=body,
        footer=[],
        page_key="risk_page",
        prev_cb="sr:rkp",
        next_cb="sr:rkn",
        indicator_cb="sr:rkpage",
        back="sr:m",
    )


def _units(lines: List[str], label: str, units: Dict[str, Any]) -> None:
    if not units:
        lines.append(f"{label}: unavailable")
        return
    for unit, amount in sorted(units.items()):
        lines.append(f"{label} ({unit}): {portfolio.format_money(amount)} {unit}")


def _equity(desk: Any, state: Any) -> ReportView:
    snapshot = _scope(state, _report_snapshot(desk, state))
    state.report["view"] = "equity"
    info = portfolio.total_equity(snapshot)
    header = ["💼 Total Equity", "", _freshness(snapshot), ""]
    _units(header, "Total Equity", info["equity_units"])
    _units(header, "Available Balance", info["available_units"])
    _units(header, "Margin in Use", info["margin_units"])
    _native_lines(header, "Floating PnL", info["floating_pnl_units"], signed=True)

    # The coverage section contributes to the paginated body so that EVERY
    # failed / excluded / unavailable account is listed with its reason.
    cov_header, cov_body = _coverage_section(snapshot)
    header.extend(cov_header)

    # EVERY unavailable / fallback metric is listed — never a truncated
    # subset.  The count is part of the header so it shows on every page.
    missing = list(info["missing"] or [])
    if missing:
        header.append("")
        header.append(f"Unavailable / fallback metrics: {len(missing)} total")
    body: List[str] = list(cov_body)
    for item in missing:
        body.append(f"• {item}")
    if info["incomplete"]:
        body.append("Warning: equity is incomplete; units are not converted.")
    return _paginated_view(
        state,
        header=header,
        body=body,
        footer=[],
        page_key="equity_page",
        prev_cb="sr:eqp",
        next_cb="sr:eqn",
        indicator_cb="sr:eqpage",
        back="sr:m",
    )


def _total_pnl(desk: Any, state: Any) -> ReportView:
    snapshot = _scope(state, _report_snapshot(desk, state))
    state.report["view"] = "total_pnl"
    info = portfolio.total_floating_pnl(snapshot)
    header = ["💰 Total Floating PnL", "", _freshness(snapshot), ""]
    _native_lines(header, "Floating PnL", info["units"], signed=True)
    header.append(f"Open Positions: {info['open_positions']}")
    header.append(f"Exchanges: {info['exchanges']}")
    header.append(f"Positions coverage: {info['accounts_ok']}/{info['accounts']} accounts" + (" · PARTIAL" if info["incomplete"] else ""))
    _native_lines(header, "Long PnL", info["long_units"], signed=True)
    _native_lines(header, "Short PnL", info["short_units"], signed=True)
    cov_header, cov_body = _coverage_section(snapshot)
    header.extend(cov_header)
    return _paginated_view(
        state,
        header=header,
        body=list(cov_body),
        footer=[],
        page_key="total_pnl_page",
        prev_cb="sr:tpp",
        next_cb="sr:tpn",
        indicator_cb="sr:tppage",
        back="sr:m",
    )


def _pnl_by_exchange(desk: Any, state: Any) -> ReportView:
    snapshot = _scope(state, _report_snapshot(desk, state))
    state.report["view"] = "exchange_pnl"
    rows = portfolio.pnl_by_exchange(snapshot)
    lines = ["🏦 PnL by Exchange", "", _freshness(snapshot), ""]
    if not rows:
        lines.append("No exchanges in the selected scope.")
    for row in rows:
        partial = " (PARTIAL)" if row["incomplete"] else ""
        if row["pnl_any"]:
            lines.append(f"{row['exchange']}:{partial}")
            _native_lines(lines, "  PnL", row["units"], signed=True)
        else:
            lines.append(f"{row['exchange']}: PnL unavailable{partial}")
    info = portfolio.total_floating_pnl(snapshot)
    lines += ["", "PORTFOLIO PnL (unconverted):"]
    _native_lines(lines, "  PnL", info["units"], signed=True)
    cov_header, cov_body = _coverage_section(snapshot)
    state.report["exchange_rows"] = rows
    buttons: List[List[Dict[str, str]]] = []
    page = max(0, int(state.report.get("exchange_page", 0)))
    page_size = _PAGE_SIZE
    page_count = max(1, (len(rows) + page_size - 1) // page_size)
    page = min(page, page_count - 1)
    state.report["exchange_page"] = page
    begin = page * page_size
    visible = rows[begin : begin + page_size]
    for index, row in enumerate(visible, begin):
        buttons.append([_b(f"{row['exchange']} accounts", f"sr:ex:{index}")])
    if page_count > 1:
        nav: List[Dict[str, str]] = []
        if page > 0:
            nav.append(_b("◀ Prev", "sr:ep"))
        nav.append(_b(f"{page + 1}/{page_count}", "sr:e"))
        if page + 1 < page_count:
            nav.append(_b("Next ▶", "sr:en"))
        buttons.append(nav)
    buttons.append(_standard_nav(back="sr:m"))
    if cov_body:
        # The coverage list is paginated independently of the exchange rows.
        cov_pages = _paginate_lines(cov_header, cov_body, [])
        cov_page = max(0, int(state.report.get("exchange_coverage_page", 0)))
        cov_page = min(cov_page, len(cov_pages) - 1)
        state.report["exchange_coverage_page"] = cov_page
        cov_lines = _enforce_message_limit(list(cov_pages[cov_page]))
        lines = lines + [""] + cov_lines
        if len(cov_pages) > 1:
            cov_nav: List[Dict[str, str]] = []
            if cov_page > 0:
                cov_nav.append(_b("◀ Prev", "sr:ecp"))
            cov_nav.append(_b(f"{cov_page + 1}/{len(cov_pages)}", "sr:ecpage"))
            if cov_page + 1 < len(cov_pages):
                cov_nav.append(_b("Next ▶", "sr:ecn"))
            buttons.append(cov_nav)
    return ReportView("\n".join(lines), buttons)


def _positions(desk: Any, state: Any) -> ReportView:
    snapshot = _scope(state, _report_snapshot(desk, state))
    state.report["view"] = "positions"
    groups = portfolio.positions_by_symbol(snapshot)
    state.report["position_groups"] = groups
    page = max(0, int(state.report.get("page", 0)))
    page_size = _PAGE_SIZE
    page_count = max(1, (len(groups) + page_size - 1) // page_size)
    page = min(page, page_count - 1)
    state.report["page"] = page
    begin = page * page_size
    rows = groups[begin : begin + page_size]
    lines = ["📊 Positions by Symbol", "", _freshness(snapshot)]
    if not rows:
        lines += ["", "No open positions."]
    for index, group in enumerate(rows, begin):
        pnl = _format_pnl_units(group.units) if group.pnl_any else "—"
        lines.append(
            f"{group.display_symbol} {group.side} | Volume: {format(group.volume, 'f')} | PnL: {pnl}"
        )
    info = portfolio.total_floating_pnl(snapshot)
    lines += ["", "Overall floating PnL (unconverted):"]
    _native_lines(lines, "  PnL", info["units"], signed=True)
    cov_header, cov_body = _coverage_section(snapshot)
    buttons: List[List[Dict[str, str]]] = []
    for index, group in enumerate(rows, begin):
        buttons.append([_b(f"{group.display_symbol} {group.side}", f"sr:d:{index}")])
    if page_count > 1:
        nav: List[Dict[str, str]] = []
        if page > 0:
            nav.append(_b("◀ Prev", "sr:pp"))
        nav.append(_b(f"{page + 1}/{page_count}", "sr:p"))
        if page + 1 < page_count:
            nav.append(_b("Next ▶", "sr:pn"))
        buttons.append(nav)
    if cov_body:
        # The coverage list is paginated independently of the symbol rows.
        cov_pages = _paginate_lines(cov_header, cov_body, [])
        cov_page = max(0, int(state.report.get("positions_coverage_page", 0)))
        cov_page = min(cov_page, len(cov_pages) - 1)
        state.report["positions_coverage_page"] = cov_page
        lines = lines + [""] + _enforce_message_limit(list(cov_pages[cov_page]))
        if len(cov_pages) > 1:
            cov_nav: List[Dict[str, str]] = []
            if cov_page > 0:
                cov_nav.append(_b("◀ Prev", "sr:pcp"))
            cov_nav.append(_b(f"{cov_page + 1}/{len(cov_pages)}", "sr:pcpage"))
            if cov_page + 1 < len(cov_pages):
                cov_nav.append(_b("Next ▶", "sr:pcn"))
            buttons.append(cov_nav)
    buttons.append(_standard_nav(back="sr:m"))
    return ReportView("\n".join(lines), buttons)


def _position_detail(state: Any, index_text: str) -> ReportView:
    groups = state.report.get("position_groups") or []
    try:
        group = groups[int(index_text)]
    except (ValueError, IndexError, TypeError):
        return _positions(None, state)  # snapshot is cached; desk not used

    header: List[str] = [
        f"📊 {group.display_symbol} {group.side}",
        "",
        f"Aggregated volume: {format(group.volume, 'f')}",
        "Aggregated floating PnL (unconverted):",
    ]
    _native_lines(header, "  PnL", group.units, signed=True)

    # Every contributing position is listed — never a truncated subset.
    contributors = sorted(
        group.contributors,
        key=lambda p: (
            str(p.exchange or "").lower(),
            str(p.account_label or "").lower(),
            str(p.exchange_instrument or ""),
            str(p.side or ""),
        ),
    )
    # The count belongs to the HEADER so every page states the full total.
    header.append("")
    header.append(f"Contributing open positions: {len(contributors)} total")
    body: List[str] = []
    for pos in contributors:
        body.append(_position_line(pos))

    state.report["position_detail_index"] = str(index_text)
    return _paginated_view(
        state,
        header=header,
        body=body,
        footer=[],
        page_key="position_detail_page",
        prev_cb="sr:dp2",
        next_cb="sr:dn2",
        indicator_cb="sr:d2page",
        back="sr:p",
    )


def _set_settings(state: Any, *, sort: Optional[str] = None, filter_kind: Optional[str] = None) -> ReportView:
    settings = _view_settings(state)
    if sort is not None:
        settings["net_sort"] = sort
    if filter_kind is not None:
        settings["net_filter"] = filter_kind
    state.report["net_page"] = 0
    return _net_positions_view(None, state)


def _protection_start(state: Any, operation: str) -> ReportView:
    """Begin the aggregate protection flow for the selected instrument.

    The instrument is taken from the report state that the instrument-detail
    screen already established.  Nothing is written here — the flow always
    goes through direction, price, account selection, preview and confirm.
    """
    state.report[summative_protection_ui.OPERATION_KEY] = operation
    state.report.pop(summative_protection_ui.PLAN_KEY, None)
    state.report.pop(summative_protection_ui.ACCOUNTS_KEY, None)
    state.report.pop(summative_protection_ui.DIRECTION_KEY, None)
    state.report.pop(summative_protection_ui.PRICE_KEY, None)
    view = summative_protection_ui.direction_screen(state)
    return ReportView(view.text, view.buttons)


def _protection_route(state: Any, suffix: str, desk: Any = None) -> ReportView:
    """Route a ``sr:prot:`` callback through the protection flow."""
    prefix = summative_protection_ui.PROT_PREFIX + ":"
    parts = suffix[len(prefix):].split(":")
    action = parts[0] if parts else ""
    rest = parts[1:]

    if action == "pick":
        # The picker button already encodes the instrument AND the direction,
        # so the user is never asked for the direction again.
        entries = summative_protection_ui.instrument_direction_entries(state)
        try:
            index = int(rest[0]) if rest else -1
        except (TypeError, ValueError):
            index = -1
        if not (0 <= index < len(entries)):
            # An out-of-range index falls back to the picker itself.
            return _protection_picker_view(state)
        entry = entries[index]
        state.report[summative_protection_ui.INSTRUMENT_KEY] = entry["instrument_key"]
        state.report[summative_protection_ui.DIRECTION_KEY] = entry["side"]
        # Default scope: ALL eligible exchanges and accounts.  No separate
        # account-selection step is required.
        state.report[summative_protection_ui.ACCOUNTS_KEY] = None
        state.report.pop(summative_protection_ui.PRICE_KEY, None)
        state.report.pop(summative_protection_ui.PLAN_KEY, None)
        view = summative_protection_ui.instrument_menu_screen(state)
        return ReportView(view.text, view.buttons)

    if action == "leg":
        # The user chose which protection leg to change on a known
        # instrument/direction.  The operation follows from the leg.
        leg = (rest[0] if rest else "tp").lower()
        if leg not in ("tp", "sl"):
            leg = "tp"
        state.report[summative_protection_ui.LEG_KEY] = leg
        operation = {
            "tp": protection.OP_SET_TP,
            "sl": protection.OP_SET_SL,
        }[leg]
        state.report[summative_protection_ui.OPERATION_KEY] = operation
        state.report.pop(summative_protection_ui.PRICE_KEY, None)
        state.report.pop(summative_protection_ui.PLAN_KEY, None)
        view = summative_protection_ui.leg_price_screen(state)
        return ReportView(view.text, view.buttons)

    if action == "cancel":
        # Cancelling abandons the pending operation entirely and clears the
        # stored price, so a stale confirmation can never be used.
        state.report.pop(summative_protection_ui.PRICE_KEY, None)
        state.report.pop(summative_protection_ui.PLAN_KEY, None)
        state.report.pop(summative_protection_ui.LEG_KEY, None)
        return _actions_menu(desk, state)

    if action == "price-set":
        # The price was carried by the callback.  The wizard intercepts this
        # route and validates the price before it reaches here, so the
        # preview is rendered directly.
        view = summative_protection_ui.preview_screen(state, desk)
        return ReportView(view.text, view.buttons)

    if action == "back" and rest and rest[0] == "menu":
        # Back from the leg price prompt returns to the instrument menu.
        state.report.pop(summative_protection_ui.PRICE_KEY, None)
        view = summative_protection_ui.instrument_menu_screen(state)
        return ReportView(view.text, view.buttons)

    if action == "dir":
        direction = rest[0] if rest else protection.DIRECTION_LONG
        if protection.normalize_direction(direction) is None:
            return _protection_start(state, state.report.get(summative_protection_ui.OPERATION_KEY) or "set_tp")
        state.report[summative_protection_ui.DIRECTION_KEY] = direction
        view = summative_protection_ui.price_screen(state)
        return ReportView(view.text, view.buttons)

    if action == "price":
        operation = state.report.get(summative_protection_ui.OPERATION_KEY) or "set_tp"
        if protection.is_removal(operation):
            # A removal needs no price: the leg that is currently set is
            # simply cancelled.  Go straight to the account selection.
            view = summative_protection_ui.accounts_screen(state)
            return ReportView(view.text, view.buttons)
        # The price itself arrives as free text; this screen only prompts.
        view = summative_protection_ui.price_screen(state)
        return ReportView(view.text, view.buttons)

    if action == "acct":
        if rest and rest[0] == "all":
            state.report[summative_protection_ui.ACCOUNTS_KEY] = None
        elif rest:
            try:
                index = int(rest[0])
            except (TypeError, ValueError):
                index = -1
            keys = _protection_account_keys(state)
            if 0 <= index < len(keys):
                chosen = set(state.report.get(summative_protection_ui.ACCOUNTS_KEY) or [])
                chosen.add(keys[index])
                state.report[summative_protection_ui.ACCOUNTS_KEY] = sorted(chosen)
        view = summative_protection_ui.accounts_screen(state)
        return ReportView(view.text, view.buttons)

    if action == "preview":
        view = summative_protection_ui.preview_screen(state, desk)
        return ReportView(view.text, view.buttons)

    if action == "back":
        target = rest[0] if rest else "dir"
        if target == "dir":
            view = summative_protection_ui.direction_screen(state)
        elif target == "price":
            view = summative_protection_ui.price_screen(state)
        else:
            view = summative_protection_ui.accounts_screen(state)
        return ReportView(view.text, view.buttons)

    if action == "confirm":
        # The confirm step only renders the plan.  The actual write happens
        # in the background job dispatched by the wizard.
        view = summative_protection_ui.preview_screen(state, desk)
        return ReportView(view.text, view.buttons)

    return _protection_start(state, state.report.get(summative_protection_ui.OPERATION_KEY) or "set_tp")


def _protection_account_keys(state: Any) -> List[str]:
    """The account keys offered on the account-selection screen."""
    direction = state.report.get(summative_protection_ui.DIRECTION_KEY) or protection.DIRECTION_LONG
    keys: List[str] = []
    seen = set()
    for target in summative_protection_ui.candidates_for(state, direction):
        key = f"{target.exchange}/{target.account}"
        if key not in seen:
            seen.add(key)
            keys.append(key)
    return sorted(keys)


def _action_stub(state: Any, action: str) -> ReportView:
    """Read-only stubs for the future Set TP / Set SL / Close 50% / Close 100% buttons."""
    lines = [
        f"🛑 {action}",
        "",
        "Read-only stub.",
        "This action is not enabled yet — it would submit, cancel, or close positions.",
        "When enabled, this screen will collect a confirm step before execution.",
        "",
        "No exchange writes were performed.",
    ]
    return ReportView("\n".join(lines), _standard_nav(back="sr:a"))


def handle(desk: Any, state: Any, suffix: str) -> ReportView:
    """Route a ``sr:`` callback.  Menu and position navigation are live."""
    if suffix in {"summative_report", "sr:m", "sr:refresh"}:
        return _menu(desk, state, refresh=suffix == "sr:refresh")
    if suffix in {"sr:h", "sr:home"}:
        return _home(desk, state)
    if suffix == "sr:n":
        return _net_positions_view(desk, state)
    if suffix == "sr:a":
        return _actions_menu(desk, state)
    if suffix in ("sr:atsl", "sr:atlp", "sr:atln"):
        # The centralized aggregate TP/SL workflow.  The picker is built from
        # the cached snapshot, so it needs no new exchange query.
        if suffix == "sr:atlp":
            state.report["picker_page"] = max(
                0, int(state.report.get("picker_page", 0)) - 1
            )
        elif suffix == "sr:atln":
            state.report["picker_page"] = (
                int(state.report.get("picker_page", 0)) + 1
            )
        return _protection_picker_view(state)
    if suffix == "sr:s":
        return _settings_menu(desk, state)
    if suffix == "sr:p":
        return _positions(desk, state)
    if suffix == "sr:e":
        return _pnl_by_exchange(desk, state)
    if suffix == "sr:t":
        return _total_pnl(desk, state)
    if suffix == "sr:q":
        return _equity(desk, state)
    if suffix == "sr:r":
        return _risk(desk, state)
    if suffix == "sr:f":
        return _filter_exchanges(desk, state)
    if suffix == "sr:all":
        state.report.pop("filter_exchange", None)
        state.report.pop("filter_account", None)
        return _menu(desk, state)
    if suffix == "sr:allx":
        state.report.pop("filter_account", None)
        return _menu(desk, state)
    if suffix.startswith("sr:fx:"):
        try:
            exchange = (state.report.get("filter_exchanges") or [])[int(suffix.rsplit(":", 1)[-1])]
        except (ValueError, IndexError):
            return _filter_exchanges(desk, state)
        state.report["filter_exchange"] = exchange
        state.report.pop("filter_account", None)
        return _filter_accounts(desk, state)
    if suffix.startswith("sr:fa:"):
        try:
            account = (state.report.get("filter_accounts") or [])[int(suffix.rsplit(":", 1)[-1])]
        except (ValueError, IndexError):
            return _filter_accounts(desk, state)
        return _account_detail(desk, state, account)
    if suffix.startswith("sr:ex:"):
        try:
            exchange = (state.report.get("exchange_rows") or [])[int(suffix.rsplit(":", 1)[-1])]["exchange"]
        except (ValueError, IndexError, KeyError):
            return _pnl_by_exchange(desk, state)
        return _exchange_accounts(desk, state, exchange)
    if suffix.startswith("sr:ea:"):
        try:
            account = (state.report.get("exchange_accounts") or [])[int(suffix.rsplit(":", 1)[-1])]
        except (ValueError, IndexError):
            return _pnl_by_exchange(desk, state)
        return _account_detail(desk, state, account)
    if suffix == "sr:pp":
        state.report["page"] = max(0, int(state.report.get("page", 0)) - 1)
        return _positions(desk, state)
    if suffix == "sr:pn":
        state.report["page"] = int(state.report.get("page", 0)) + 1
        return _positions(desk, state)
    if suffix == "sr:ep":
        state.report["exchange_page"] = max(0, int(state.report.get("exchange_page", 0)) - 1)
        return _pnl_by_exchange(desk, state)
    if suffix == "sr:en":
        state.report["exchange_page"] = int(state.report.get("exchange_page", 0)) + 1
        return _pnl_by_exchange(desk, state)
    if suffix == "sr:np":
        state.report["net_page"] = max(0, int(state.report.get("net_page", 0)) - 1)
        return _net_positions_view(desk, state)
    if suffix == "sr:nn":
        state.report["net_page"] = int(state.report.get("net_page", 0)) + 1
        return _net_positions_view(desk, state)
    # -- pagination for the extended report sections -------------------
    # Each counter is stored in state.report so the view is rebuilt from the
    # cached snapshot; paging never issues a new exchange query.
    if suffix == "sr:rkp":
        state.report["risk_page"] = max(0, int(state.report.get("risk_page", 0)) - 1)
        return _risk(desk, state)
    if suffix == "sr:rkn":
        state.report["risk_page"] = int(state.report.get("risk_page", 0)) + 1
        return _risk(desk, state)
    if suffix == "sr:rkpage":
        return _risk(desk, state)
    if suffix == "sr:adp":
        state.report["account_detail_page"] = max(
            0, int(state.report.get("account_detail_page", 0)) - 1
        )
        return _account_detail(desk, state, _account_by_key(state))
    if suffix == "sr:adn":
        state.report["account_detail_page"] = (
            int(state.report.get("account_detail_page", 0)) + 1
        )
        return _account_detail(desk, state, _account_by_key(state))
    if suffix == "sr:adpage":
        return _account_detail(desk, state, _account_by_key(state))
    if suffix == "sr:eqp":
        state.report["equity_page"] = max(
            0, int(state.report.get("equity_page", 0)) - 1
        )
        return _equity(desk, state)
    if suffix == "sr:eqn":
        state.report["equity_page"] = int(state.report.get("equity_page", 0)) + 1
        return _equity(desk, state)
    if suffix == "sr:eqpage":
        return _equity(desk, state)
    if suffix == "sr:tpp":
        state.report["total_pnl_page"] = max(
            0, int(state.report.get("total_pnl_page", 0)) - 1
        )
        return _total_pnl(desk, state)
    if suffix == "sr:tpn":
        state.report["total_pnl_page"] = int(state.report.get("total_pnl_page", 0)) + 1
        return _total_pnl(desk, state)
    if suffix == "sr:tppage":
        return _total_pnl(desk, state)
    if suffix == "sr:ecp":
        state.report["exchange_coverage_page"] = max(
            0, int(state.report.get("exchange_coverage_page", 0)) - 1
        )
        return _pnl_by_exchange(desk, state)
    if suffix == "sr:ecn":
        state.report["exchange_coverage_page"] = (
            int(state.report.get("exchange_coverage_page", 0)) + 1
        )
        return _pnl_by_exchange(desk, state)
    if suffix == "sr:ecpage":
        return _pnl_by_exchange(desk, state)
    if suffix == "sr:pcp":
        state.report["positions_coverage_page"] = max(
            0, int(state.report.get("positions_coverage_page", 0)) - 1
        )
        return _positions(desk, state)
    if suffix == "sr:pcn":
        state.report["positions_coverage_page"] = (
            int(state.report.get("positions_coverage_page", 0)) + 1
        )
        return _positions(desk, state)
    if suffix == "sr:pcpage":
        return _positions(desk, state)
    if suffix == "sr:ncp":
        state.report["net_coverage_page"] = max(
            0, int(state.report.get("net_coverage_page", 0)) - 1
        )
        return _net_positions_view(desk, state)
    if suffix == "sr:ncn":
        state.report["net_coverage_page"] = (
            int(state.report.get("net_coverage_page", 0)) + 1
        )
        return _net_positions_view(desk, state)
    if suffix == "sr:ncpage":
        return _net_positions_view(desk, state)
    if suffix == "sr:dpage":
        # The page indicator re-renders the current detail page.  It must not
        # reuse a route prefix ("sr:nd" is the instrument route), or pressing
        # it would navigate away instead of staying put.
        return _net_position_detail(state, str(state.report.get("detail_index", 0)))
    if suffix == "sr:d2page":
        return _position_detail(
            state, str(state.report.get("position_detail_index", 0))
        )
    if suffix == "sr:dp":
        state.report["detail_page"] = max(0, int(state.report.get("detail_page", 0)) - 1)
        return _net_position_detail(state, str(state.report.get("detail_index", 0)))
    if suffix == "sr:dn":
        state.report["detail_page"] = int(state.report.get("detail_page", 0)) + 1
        return _net_position_detail(state, str(state.report.get("detail_index", 0)))
    if suffix == "sr:dp2":
        state.report["position_detail_page"] = max(
            0, int(state.report.get("position_detail_page", 0)) - 1
        )
        return _position_detail(
            state, str(state.report.get("position_detail_index", 0))
        )
    if suffix == "sr:dn2":
        state.report["position_detail_page"] = (
            int(state.report.get("position_detail_page", 0)) + 1
        )
        return _position_detail(
            state, str(state.report.get("position_detail_index", 0))
        )
    if suffix.startswith("sr:d:"):
        # Entering a symbol-side detail starts at its first page.
        state.report["position_detail_page"] = 0
        return _position_detail(state, suffix.rsplit(":", 1)[-1])
    if suffix.startswith("sr:nd:"):
        # Entering an instrument detail starts at its first page.  The page
        # counter is only preserved when the SAME instrument is re-rendered
        # (e.g. by the Prev/Next buttons, which use sr:dp / sr:dn).
        state.report["detail_page"] = 0
        return _net_position_detail(state, suffix.rsplit(":", 1)[-1])
    if suffix == "sr:long":
        return _set_settings(state, filter_kind="long")
    if suffix == "sr:short":
        return _set_settings(state, filter_kind="short")
    if suffix == "sr:allf":
        return _set_settings(state, filter_kind="all")
    if suffix == "sr:snet":
        return _set_settings(state, sort="net")
    if suffix == "sr:sgross":
        return _set_settings(state, sort="gross")
    if suffix == "sr:spnl":
        return _set_settings(state, sort="pnl")
    if suffix == "sr:atp":
        return _protection_start(state, "set_tp")
    if suffix == "sr:asl":
        return _protection_start(state, "set_sl")
    if suffix == "sr:rtp":
        return _protection_start(state, "remove_tp")
    if suffix == "sr:rsl":
        return _protection_start(state, "remove_sl")
    if suffix.startswith(summative_protection_ui.PROT_PREFIX + ":"):
        return _protection_route(state, suffix, desk)
    if suffix == "sr:c50":
        return _action_stub(state, "Close 50%")
    if suffix == "sr:c100":
        return _action_stub(state, "Close 100%")
    if suffix == "sr:asym":
        return _action_stub(state, "Close symbol — choose")
    if suffix == "sr:aex":
        return _action_stub(state, "Close exchange — choose")
    if suffix == "sr:acancel":
        return _action_stub(state, "Cancel all orders — confirm")
    return _menu(desk, state)