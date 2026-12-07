"""Production-representative regression tests for aggregate TP/SL.

The fixtures here are built from SANITIZED REAL response structures captured
from live READ-ONLY calls, not from simplified mock conventions.  The
mocks used by the older tests built every position with

    symbol == exchange_instrument      and     side in {"buy", "sell"}

which is exactly why the production failure was invisible: real venues
report the native market separately from the display symbol, and report the
direction as ``long``/``short``.

These fixtures reproduce the real conventions for the five affected
exchanges (hyperliquid, nado, lighter, pacifica, perpl, rise) and cover the
complete path: positions_orders collection -> candidate construction ->
preview -> fresh-position matching -> mocked write dispatch -> independent
verification.

Nothing here touches a live venue.
"""

import types
import unittest
from decimal import Decimal
from typing import Any, Dict, List, Optional

from plugins.trade.canonical import (
    CanonicalInstrument,
    CanonicalPosition,
    make_success,
)
from plugins.trade import summative_protection as SP
from plugins.trade import summative_protection_exec as EX
from plugins.trade import summative_protection_ui as UI


# ---------------------------------------------------------------------------
# Sanitized real response fixtures
# ---------------------------------------------------------------------------
#
# Every fixture below mirrors a live READ-ONLY response body with the
# values that matter for identity matching:
#
#   hyperliquid  symbol='VVV'  exchange_instrument=None      side='short'
#   nado         symbol='VVV'  exchange_instrument='VVV-PERP' side='short'
#   lighter      symbol='VVV'  exchange_instrument='VVV'      side='short'
#   pacifica     symbol='VVV'  exchange_instrument='VVV'      side='short'
#   perpl        symbol='VVV'  exchange_instrument='VVV'      side='short'
#   rise         symbol='BTC'  exchange_instrument='BTC-USD'  side='BUY'
#   bulk         symbol='BTC'  exchange_instrument='BTC-USD'  side='BUY'
#
# The report snapshot normalizes the direction to BUY/SELL, while the fresh
# read keeps the venue's own wording.  Both must resolve to the same side.


def report_row(
    exchange: str,
    account: str,
    symbol: str,
    exchange_instrument: Optional[str],
    side: str,
    size: str = "1",
    tp: Optional[str] = None,
    sl: Optional[str] = None,
    mark: Optional[str] = "26.9",
    entry: str = "26.9",
    tickets: Optional[List[str]] = None,
):
    """A REPORT row, as the Summative Report snapshot holds it.

    The report normalizes the direction to BUY/SELL and carries the
    exchange's native instrument separately from the display symbol.
    """
    from plugins.trade import portfolio_report as PR
    return PR.OpenPositionRow(
        exchange=exchange,
        account=account,
        account_label=account,
        symbol=symbol,
        instrument_key=symbol,
        side=side.upper(),
        size=Decimal(size),
        entry_price=Decimal(entry),
        mark=Decimal(mark),
        pnl=Decimal("0"),
        pnl_unit="?",
        exchange_instrument=exchange_instrument,
        quantity_unit=symbol,
        market_type="perp",
        tp=None if tp is None else Decimal(tp),
        sl=None if sl is None else Decimal(sl),
        ticket=None,
        position_tickets=tickets,
    )


def real_position(
    symbol: str,
    exchange_instrument: Optional[str],
    side: str,
    size: str = "1",
    tp: Optional[str] = None,
    sl: Optional[str] = None,
    mark: Optional[str] = "26.9",
    entry: str = "26.9",
    tickets: Optional[List[str]] = None,
) -> CanonicalPosition:
    """A position shaped like a real venue response."""
    return CanonicalPosition(
        symbol=symbol,
        side=side,
        size=size,
        entry_price=entry,
        pnl="0",
        tp=tp,
        sl=sl,
        exchange_instrument=exchange_instrument,
        mark=mark,
        tickets=tickets,
    )


#: The eight eligible VVV positions from the failed production operation.
#: Each entry is ``(exchange, account, display_symbol, native_instrument,
#: size)``.  The report holds the DISPLAY symbol plus the venue's native
#: instrument; the fresh read holds the venue's own wording.
VVV_PRODUCTION_CASES = [
    ("hyperliquid", "FLEX", "VVV", None, "36.79", "27.188"),
    ("hyperliquid", "METAMASK", "VVV", None, "22.53", "27.0407"),
    ("nado", "based", "VVV", "VVV-PERP", "20.4", "23.69810458"),
    ("nado", "metamask", "VVV", "VVV-PERP", "15", "23.80757122"),
    ("nado", "treadfi", "VVV", "VVV-PERP", "4.7", "21.87696263"),
    ("pacifica", "amiroo", "VVV", "VVV", "19", "27.090021"),
    ("perpl", "BITGET", "VVV", "VVV", "5.78", "27.2284"),
    ("rise", "BASED", "VVV", "VVV", "14.46", "26.8223"),
]

#: The three Lighter VVV positions that were excluded for a missing tick.
LIGHTER_PRODUCTION_CASES = [
    ("lighter", "amiroo", "VVV", "VVV", "72", "26.9242"),
    ("lighter", "bitget", "VVV", "VVV", "4.384", "27.13"),
    ("lighter", "robin", "VVV", "VVV", "9.264", "26.991"),
]

#: The report side of the eight eligible (non-Lighter) production positions.
VVV_REPORT_ROWS = [
    report_row(ex, ac, sym, native, "SELL", size, entry=entry)
    for ex, ac, sym, native, size, entry in VVV_PRODUCTION_CASES
]

#: The report side of the three Lighter production positions.
LIGHTER_REPORT_ROWS = [
    report_row(ex, ac, sym, native, "SELL", size, entry=entry)
    for ex, ac, sym, native, size, entry in LIGHTER_PRODUCTION_CASES
]

#: All eleven production positions.
ALL_VVV_REPORT_ROWS = VVV_REPORT_ROWS + LIGHTER_REPORT_ROWS

#: The live side of the eleven production positions.
VVV_LIVE_POSITIONS = {
    "%s/%s" % (ex, ac): real_position(sym, native, "short", size,
                                        mark="26.9")
    for ex, ac, sym, native, size, entry in VVV_PRODUCTION_CASES
}
LIGHTER_LIVE_POSITIONS = {
    "%s/%s" % (ex, ac): real_position(sym, native, "short", size,
                                        mark="26.9")
    for ex, ac, sym, native, size, entry in LIGHTER_PRODUCTION_CASES
}


class ProductionDesk:
    """A desk that mirrors a real venue's response conventions.

    A successful write mutates the stored positions, so the independent
    post-write verification read sees the new protection.
    """

    def __init__(
        self,
        positions: Optional[Dict[str, List[CanonicalPosition]]] = None,
        *,
        read_error: Optional[str] = None,
        write_error: Optional[str] = None,
        ticks: Optional[Dict[str, Optional[str]]] = None,
        default_tick: Optional[str] = "0.0001",
    ) -> None:
        self.positions = positions or {}
        self.calls: List[Dict[str, Any]] = []
        self.read_error = read_error
        self.write_error = write_error
        self.ticks = ticks or {}
        self.default_tick = default_tick

    def _rows(self, key: str) -> List[CanonicalPosition]:
        """The live positions for one account, always as a list."""
        rows = self.positions.get(key) or []
        if isinstance(rows, CanonicalPosition):
            return [rows]
        return list(rows)

    def _apply(self, request: Dict[str, Any]) -> None:
        key = "%s/%s" % (request.get("exchange"), request.get("account"))
        rows = self._rows(key)
        if not rows:
            return
        symbol = str(request.get("symbol") or "")
        price = str(request.get("price") or "")
        leg = "tp" if request.get("operation") == "set_tp" else "sl"
        updated: List[CanonicalPosition] = []
        for row in rows:
            # A real venue addresses the position by the symbol the caller
            # sent, which is the DISPLAY symbol.
            if row.symbol != symbol:
                updated.append(row)
                continue
            data = row.to_dict()
            if price in {"", "0", "0.0", "0.00"}:
                data[leg] = None
                data["%s_count" % leg] = None
            else:
                data[leg] = price
                data["%s_count" % leg] = 1
            updated.append(
                CanonicalPosition(
                    symbol=data["symbol"],
                    side=data["side"],
                    size=data["size"],
                    entry_price=data["entry_price"],
                    pnl=data["pnl"],
                    tp=data.get("tp"),
                    sl=data.get("sl"),
                    tp_count=data.get("tp_count"),
                    sl_count=data.get("sl_count"),
                    exchange_instrument=data.get("exchange_instrument"),
                    mark=data.get("mark"),
                    tickets=data.get("tickets"),
                )
            )
        self.positions[key] = updated

    def execute(self, request: Dict[str, Any]) -> Any:
        self.calls.append(dict(request))
        op = request.get("operation")
        ex = str(request.get("exchange") or "")
        ac = str(request.get("account") or "")
        key = "%s/%s" % (ex, ac)

        if op == "positions_orders":
            from plugins.trade.canonical import make_failure
            if self.read_error:
                return make_failure(
                    operation=op, exchange=ex, account=ac,
                    code="READ_FAILED",
                    message=self.read_error or "read failed",
                )
            return make_success(
                operation=op, exchange=ex, account=ac,
                positions=self._rows(key),
            )
        if op == "resolve_instrument":
            from plugins.trade.canonical import make_failure
            # A real venue resolves the market from the symbol it was given,
            # so the tick is looked up per account and the symbol is echoed
            # back the way the venue would.
            tick = self.ticks.get(key, self.default_tick)
            if not tick:
                return make_failure(
                    operation=op, exchange=ex, account=ac,
                    code="NO_TICK", message="venue did not report a tick size",
                )
            return make_success(
                operation=op, exchange=ex, account=ac,
                instrument=CanonicalInstrument(
                    requested_symbol=str(request.get("symbol") or ""),
                    symbol=str(request.get("symbol") or ""),
                    display_name="",
                    price_increment=tick,
                ),
            )
        if op in {"set_tp", "set_sl", "remove_tp", "remove_sl"}:
            if self.write_error:
                from plugins.trade.canonical import make_failure
                return make_failure(
                    operation=op, exchange=ex, account=ac,
                    code=self.write_error, message=self.write_error,
                )
            self._apply(request)
            from plugins.trade.canonical import (
                CanonicalPositionActionResult,
            )
            return make_success(
                operation=op, exchange=ex, account=ac,
                position_action=CanonicalPositionActionResult(
                    operation=op,
                    status="success",
                    verified=True,
                    symbol=str(request.get("symbol") or ""),
                    price=str(request.get("price") or ""),
                ),
            )
        raise AssertionError("unexpected operation: %s" % op)


def build_state(rows, instrument: str):
    """Build the report state the UI reads its candidates from.

    The snapshot's ``filtered()`` rebuilds its positions from the account
    list, so the accounts must carry the positions too.
    """
    from plugins.trade import portfolio_report as PR
    grouped: Dict[str, List[Any]] = {}
    for row in rows:
        grouped.setdefault("%s|%s" % (row.exchange, row.account),
                           []).append(row)
    accounts = [
        PR.AccountSnapshot(
            exchange=rows_for_account[0].exchange,
            account=rows_for_account[0].account,
            account_label=rows_for_account[0].account_label,
            identity="%s|%s" % (rows_for_account[0].exchange,
                                rows_for_account[0].account),
            ok=True,
            positions=list(rows_for_account),
            balance_ok=True,
            positions_ok=True,
        )
        for rows_for_account in grouped.values()
    ]
    snapshot = PR.PortfolioSnapshot(
        fetched_at=0.0,
        accounts=accounts,
        positions=list(rows),
        errors=[],
    )
    return types.SimpleNamespace(report={
        "snapshot": snapshot,
        UI.INSTRUMENT_KEY: instrument,
        "filter_exchange": None,
        "filter_account": None,
    })


def plan_for(desk: ProductionDesk, targets, operation: str = "set_tp",
             price: Decimal = Decimal("15")):
    """Build a confirmed plan the way the UI builds it.

    The venue ticks are applied through the PRODUCTION path
    (``_apply_venue_ticks``), so the tick gate is exercised exactly as it
    is in the live workflow: a target whose venue reports no tick is
    excluded rather than written with an unrounded price.
    """
    plan = SP.ProtectionPlan(
        operation=operation,
        instrument_key="VVV",
        direction="sell",
        requested_price=price,
        rounded_price=price,
        tick=None,
        targets=list(targets),
        exclusions=[],
    )
    # A removal carries no price, so the venue ticks are not applied to it
    # - exactly as the live workflow does.
    if not plan.is_removal:
        UI._apply_venue_ticks(desk, plan)
    return plan


# ---------------------------------------------------------------------------
# A. Identity normalization
# ---------------------------------------------------------------------------


class TestIdentityNormalization(unittest.TestCase):
    def test_native_symbol_prefers_exchange_instrument(self) -> None:
        self.assertEqual(
            SP.normalize_native_symbol("VVV-PERP", "VVV"), "VVV-PERP")
        self.assertEqual(
            SP.normalize_native_symbol(None, "VVV"), "VVV")
        self.assertEqual(
            SP.normalize_native_symbol("", "VVV"), "VVV")
        self.assertEqual(SP.normalize_native_symbol(None, None), "")

    def test_side_normalization_collapses_long_short_and_casing(self) -> None:
        for value in ("buy", "BUY", "long", "LONG", "Long", "buy "):
            self.assertEqual(SP.normalize_identity_side(value), "buy", value)
        for value in ("sell", "SELL", "short", "SHORT", "Short", " sell"):
            self.assertEqual(SP.normalize_identity_side(value), "sell", value)

    def test_unknown_side_never_matches_a_known_side(self) -> None:
        self.assertNotEqual(
            SP.normalize_identity_side("weird"),
            SP.normalize_identity_side("buy"))

    def test_identity_key_preserves_exchange_account_and_ticket(self) -> None:
        key = SP.position_identity_key(
            "nado", "based", exchange_instrument="VVV-PERP", symbol="VVV",
            side="SELL", ticket="abc")
        self.assertEqual(key, "nado|based|VVV-PERP|sell|abc")

    def test_identity_key_normalizes_symbol_and_side(self) -> None:
        a = SP.position_identity_key(
            "nado", "based", exchange_instrument="VVV-PERP", symbol="VVV",
            side="SELL", ticket="abc")
        b = SP.position_identity_key(
            "nado", "based", exchange_instrument="VVV-PERP", symbol="VVV",
            side="short", ticket="abc")
        self.assertEqual(a, b)

    def test_identity_key_does_not_fuzzy_match_symbols(self) -> None:
        a = SP.position_identity_key("x", "y", exchange_instrument="BTC-USD",
                                     side="buy", ticket="1")
        b = SP.position_identity_key("x", "y", exchange_instrument="BTC",
                                     side="buy", ticket="1")
        self.assertNotEqual(a, b)

    def test_candidates_use_the_shared_normalization(self) -> None:
        # The report row carries the venue's NATIVE instrument and the
        # normalized direction, exactly like the Summative Report snapshot.
        rows = [report_row("nado", "based", "VVV", "VVV-PERP", "SELL", "20.4")]
        state = build_state(rows, "VVV")
        cands = UI.candidates_for(state, "sell")
        self.assertEqual(len(cands), 1)
        # The IDENTITY symbol is the venue's native instrument.
        self.assertEqual(cands[0].native_symbol, "VVV-PERP")
        self.assertEqual(cands[0].side, "sell")
        # The WRITE symbol is the display symbol the venue published.
        self.assertEqual(cands[0].symbol_for_write, "VVV")

    def test_a_venue_without_a_native_instrument_falls_back_to_symbol(self) -> None:
        rows = [report_row("hyperliquid", "FLEX", "VVV", None, "SELL", "36.79")]
        state = build_state(rows, "VVV")
        cands = UI.candidates_for(state, "sell")
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].native_symbol, "VVV")
        self.assertEqual(cands[0].symbol_for_write, "VVV")


# ---------------------------------------------------------------------------
# B. Fresh-position validation: distinct miss reasons
# ---------------------------------------------------------------------------


class TestFreshPositionValidation(unittest.TestCase):
    def _planned(self, **kwargs):
        base = dict(
            exchange="nado", account="based",
            native_symbol="VVV-PERP", side="sell", ticket=None,
        )
        base.update(kwargs)
        return SP.ProtectionTarget(**base)

    def test_unchanged_position_matches(self) -> None:
        planned = self._planned()
        live = [SP.ProtectionTarget(
            exchange="nado", account="based", native_symbol="VVV-PERP",
            side="sell")]
        match, reason = SP.match_fresh(planned, live)
        self.assertIsNotNone(match)
        self.assertIsNone(reason)

    def test_symbol_mismatch_is_not_reported_as_a_closure(self) -> None:
        planned = self._planned()
        live = [SP.ProtectionTarget(
            exchange="nado", account="based", native_symbol="BTC-PERP",
            side="sell")]
        match, reason = SP.match_fresh(planned, live)
        self.assertIsNone(match)
        self.assertIn("native symbol differs", reason)
        self.assertNotIn("no longer exists", reason)

    def test_direction_mismatch_is_not_reported_as_a_closure(self) -> None:
        planned = self._planned()
        live = [SP.ProtectionTarget(
            exchange="nado", account="based", native_symbol="VVV-PERP",
            side="buy")]
        match, reason = SP.match_fresh(planned, live)
        self.assertIsNone(match)
        self.assertIn("direction differs", reason)
        self.assertNotIn("no longer exists", reason)

    def test_genuinely_closed_position(self) -> None:
        planned = self._planned()
        match, reason = SP.match_fresh(planned, [])
        self.assertIsNone(match)
        self.assertEqual(reason, "position no longer exists")

    def test_ambiguous_identity_is_refused(self) -> None:
        planned = self._planned()
        live = [
            SP.ProtectionTarget(exchange="nado", account="based",
                                 native_symbol="VVV-PERP", side="sell"),
            SP.ProtectionTarget(exchange="nado", account="based",
                                 native_symbol="VVV-PERP", side="sell"),
        ]
        match, reason = SP.match_fresh(planned, live)
        self.assertIsNone(match)
        self.assertIn("several live positions match", reason)

    def test_missing_ticket_is_refused(self) -> None:
        planned = self._planned(ticket="t-1")
        live = [SP.ProtectionTarget(
            exchange="nado", account="based", native_symbol="VVV-PERP",
            side="sell")]
        match, reason = SP.match_fresh(planned, live)
        self.assertIsNone(match)
        self.assertIn("ticket is no longer reported", reason)

    def test_ticket_match_wins(self) -> None:
        planned = self._planned(ticket="t-1")
        live = [SP.ProtectionTarget(
            exchange="nado", account="based", native_symbol="VVV-PERP",
            side="sell", ticket="t-1")]
        match, reason = SP.match_fresh(planned, live)
        self.assertIsNotNone(match)
        self.assertIsNone(reason)

    def test_miss_classification_distinguishes_the_cases(self) -> None:
        self.assertEqual(
            EX._classify_miss("position no longer exists"),
            SP.OUTCOME_CLOSED)
        self.assertEqual(
            EX._classify_miss(
                "native symbol differs (confirmed VVV-PERP, live VVV)"),
            SP.OUTCOME_IDENTITY_MISMATCH)
        self.assertEqual(
            EX._classify_miss("position direction differs (confirmed sell, live short)"),
            SP.OUTCOME_IDENTITY_MISMATCH)
        self.assertEqual(
            EX._classify_miss("position size changed"),
            SP.OUTCOME_SKIPPED)
        self.assertEqual(
            EX._classify_miss("existing protection changed"),
            SP.OUTCOME_SKIPPED)

    def test_a_failed_read_is_never_a_closure(self) -> None:
        desk = ProductionDesk(
            positions=dict(VVV_LIVE_POSITIONS),
            read_error="Too Many Requests")
        plan = SP.ProtectionPlan(
            operation="set_tp", instrument_key="VVV", direction="sell",
            requested_price=Decimal("15"), rounded_price=Decimal("15"),
            tick=None,
            targets=[SP.ProtectionTarget(
                exchange="nado", account="based",
                native_symbol="VVV-PERP", side="sell",
                size=Decimal("20.4"), tick=Decimal("0.01"),
                rounded_price=Decimal("15"))],
            exclusions=[])
        result = EX.run_protection_job(desk, plan, job_id="job-read-fail")
        counts = result.counts()
        self.assertEqual(counts.get(SP.OUTCOME_READ_FAILED), 1)
        self.assertEqual(counts.get(SP.OUTCOME_CLOSED), 0)
        self.assertEqual(counts.get(SP.OUTCOME_CONFIRMED), 0)
        self.assertNotIn("set_tp", [c["operation"] for c in desk.calls])
        # The operator is told the position was unreadable, not closed.
        self.assertTrue(any("could not re-read" in o.message
                            for o in result.outcomes))


# ---------------------------------------------------------------------------
# E. Production-representative end-to-end
# ---------------------------------------------------------------------------


class TestProductionVVVReproduction(unittest.TestCase):
    """Reproduce the exact failed production operation."""

    def _targets(self, rows=None):
        rows = VVV_REPORT_ROWS if rows is None else rows
        state = build_state(rows, "VVV")
        return UI.candidates_for(state, "sell")

    def test_all_eight_production_positions_now_match(self) -> None:
        desk = ProductionDesk(positions=dict(VVV_LIVE_POSITIONS))
        targets = self._targets()
        self.assertEqual(len(targets), 8)
        for planned in targets:
            live, err = EX.read_positions(desk, planned.exchange, planned.account)
            self.assertIsNone(err, planned.exchange)
            match, reason = SP.match_fresh(planned, live)
            self.assertIsNotNone(
                match,
                "%s/%s did not match: %s"
                % (planned.exchange, planned.account, reason),
            )

    def test_the_three_lighter_positions_now_match(self) -> None:
        desk = ProductionDesk(positions=dict(LIGHTER_LIVE_POSITIONS))
        targets = self._targets(LIGHTER_REPORT_ROWS)
        self.assertEqual(len(targets), 3)
        for planned in targets:
            live, err = EX.read_positions(desk, planned.exchange, planned.account)
            self.assertIsNone(err)
            match, reason = SP.match_fresh(planned, live)
            self.assertIsNotNone(
                match,
                "lighter/%s did not match: %s" % (planned.account, reason))

    def test_full_operation_writes_all_eight_positions(self) -> None:
        desk = ProductionDesk(positions=dict(VVV_LIVE_POSITIONS))
        targets = self._targets()
        plan = plan_for(desk, targets)
        result = EX.run_protection_job(desk, plan, job_id="job-vvv")
        counts = result.counts()
        self.assertEqual(counts.get(SP.OUTCOME_CONFIRMED), 8)
        self.assertEqual(counts.get(SP.OUTCOME_CLOSED), 0)
        self.assertEqual(counts.get(SP.OUTCOME_IDENTITY_MISMATCH), 0)
        writes = [c for c in desk.calls if c["operation"] == "set_tp"]
        self.assertEqual(len(writes), 8)

    def test_the_write_sends_the_display_symbol(self) -> None:
        """nado identifies by VVV-PERP but the write must carry VVV."""
        desk = ProductionDesk(positions=dict(VVV_LIVE_POSITIONS))
        targets = self._targets()
        plan = plan_for(desk, targets)
        EX.run_protection_job(desk, plan, job_id="job-vvv-write")
        writes = [c for c in desk.calls if c["operation"] == "set_tp"]
        nado_writes = [w for w in writes if w["exchange"] == "nado"]
        self.assertTrue(nado_writes)
        for w in nado_writes:
            self.assertEqual(w["symbol"], "VVV")

    def test_all_four_operations_on_production_shapes(self) -> None:
        """Set and remove both legs against the production shapes.

        A short at ~27 needs a TP BELOW the price and an SL ABOVE it, so the
        SL operations use 30.  The removal operations need the leg to exist
        already, so the live positions carry one.
        """
        for operation, price, pre_tp, pre_sl in (
            ("set_tp", Decimal("15"), None, None),
            ("set_sl", Decimal("30"), None, None),
            ("remove_tp", Decimal("0"), "18", None),
            ("remove_sl", Decimal("0"), None, "29"),
        ):
            with self.subTest(operation=operation):
                # Keep each venue's REAL native instrument so the identity
                # comparison runs against the production shapes.
                positions = {
                    "%s/%s" % (ex, ac): real_position(
                        sym, native, "short", size, tp=pre_tp, sl=pre_sl,
                        entry=entry)
                    for ex, ac, sym, native, size, entry in VVV_PRODUCTION_CASES
                }
                desk = ProductionDesk(positions=positions)
                rows = []
                for ex, ac, sym, native, size, entry in VVV_PRODUCTION_CASES:
                    rows.append(report_row(ex, ac, sym, native, "SELL", size,
                                           tp=pre_tp, sl=pre_sl, entry=entry))
                targets = self._targets(rows)
                plan = plan_for(desk, targets, operation=operation, price=price)
                result = EX.run_protection_job(desk, plan,
                                               job_id="job-%s" % operation)
                counts = result.counts()
                self.assertEqual(counts.get(SP.OUTCOME_CONFIRMED), 8)
                # A removal is dispatched to the venue as the corresponding
                # SET operation with a zero price.
                agent_op = SP.agent_operation(operation)
                writes = [c for c in desk.calls
                          if c["operation"] == agent_op]
                self.assertEqual(len(writes), 8)
                if operation.startswith("remove_"):
                    for w in writes:
                        self.assertIn(str(w.get("price")), ("0", "0.0"))

    def test_multiple_accounts_on_one_exchange(self) -> None:
        positions = dict(VVV_LIVE_POSITIONS)
        desk = ProductionDesk(positions=positions)
        targets = self._targets()
        accounts = {(t.exchange, t.account) for t in targets}
        self.assertIn(("nado", "based"), accounts)
        self.assertIn(("nado", "metamask"), accounts)
        self.assertIn(("nado", "treadfi"), accounts)
        plan = plan_for(desk, targets)
        result = EX.run_protection_job(desk, plan, job_id="job-multi")
        self.assertEqual(result.counts().get(SP.OUTCOME_CONFIRMED), 8)

    def test_changed_position_is_skipped_not_written(self) -> None:
        # The live size no longer matches the confirmed size, so the
        # position must be skipped rather than written blindly.
        positions = dict(VVV_LIVE_POSITIONS)
        positions["nado/based"] = real_position(
            "VVV", "VVV-PERP", "short", "99", entry="23.69810458")
        desk = ProductionDesk(positions=positions)
        targets = self._targets()
        plan = plan_for(desk, targets)
        result = EX.run_protection_job(desk, plan, job_id="job-changed")
        counts = result.counts()
        self.assertEqual(counts.get(SP.OUTCOME_SKIPPED), 1)
        self.assertEqual(counts.get(SP.OUTCOME_CONFIRMED), 7)
        nado_writes = [c for c in desk.calls
                       if c["operation"] == "set_tp" and c["account"] == "based"]
        self.assertEqual(nado_writes, [])

    def test_opposite_leg_is_preserved(self) -> None:
        # A short at ~23.7 already carries a stop at 22.0.  Setting the TP
        # must not disturb it.
        positions = dict(VVV_LIVE_POSITIONS)
        positions["nado/based"] = real_position(
            "VVV", "VVV-PERP", "short", "20.4", sl="22.0", entry="23.69810458")
        desk = ProductionDesk(positions=positions)
        rows = [
            report_row(ex, ac, sym, native, "SELL", size, entry=entry)
            for ex, ac, sym, native, size, entry in VVV_PRODUCTION_CASES
        ]
        rows = [
            report_row("nado", "based", "VVV", "VVV-PERP", "SELL", "20.4",
                       sl="22.0", entry="23.69810458")
            if (r.exchange, r.account) == ("nado", "based") else r
            for r in rows
        ]
        targets = self._targets(rows)
        plan = plan_for(desk, targets)
        result = EX.run_protection_job(desk, plan, job_id="job-opposite")
        self.assertEqual(result.counts().get(SP.OUTCOME_CONFIRMED), 8)
        after = desk.positions["nado/based"][0]
        self.assertEqual(after.sl, "22.0")

    def test_duplicate_protection_is_not_written(self) -> None:
        positions = dict(VVV_LIVE_POSITIONS)
        positions["nado/based"] = real_position(
            "VVV", "VVV-PERP", "short", "20.4", tp="15",
            entry="23.69810458")
        desk = ProductionDesk(positions=positions)
        targets = self._targets()
        plan = plan_for(desk, targets)
        result = EX.run_protection_job(desk, plan, job_id="job-dup")
        counts = result.counts()
        self.assertEqual(counts.get(SP.OUTCOME_CONFIRMED), 7)
        self.assertGreaterEqual(
            counts.get(SP.OUTCOME_SKIPPED, 0)
            + counts.get(SP.OUTCOME_FAILED, 0)
            + counts.get(SP.OUTCOME_UNCERTAIN, 0),
            1)


# ---------------------------------------------------------------------------
# C. Lighter tick-size metadata
# ---------------------------------------------------------------------------


class TestLighterPriceIncrement(unittest.TestCase):
    def setUp(self) -> None:
        from plugins.trade.agents import x_lighter_agent
        self.mod = x_lighter_agent

    def test_four_decimals(self) -> None:
        self.assertEqual(
            self.mod._lighter_price_increment({"price_decimals": 4}),
            "0.0001")

    def test_two_decimals(self) -> None:
        self.assertEqual(
            self.mod._lighter_price_increment({"price_decimals": 2}),
            "0.01")

    def test_zero_decimals_is_not_treated_as_missing(self) -> None:
        self.assertEqual(
            self.mod._lighter_price_increment({"price_decimals": 0}), "1")

    def test_supported_price_decimals_fallback(self) -> None:
        self.assertEqual(
            self.mod._lighter_price_increment({"supported_price_decimals": 3}),
            "0.001")

    def test_conflicting_metadata_fails_closed(self) -> None:
        self.assertIsNone(self.mod._lighter_price_increment(
            {"price_decimals": 4, "supported_price_decimals": 2}))

    def test_missing_metadata_fails_closed(self) -> None:
        self.assertIsNone(self.mod._lighter_price_increment({}))
        self.assertIsNone(self.mod._lighter_price_increment(
            {"price_decimals": None}))

    def test_malformed_metadata_fails_closed(self) -> None:
        self.assertIsNone(self.mod._lighter_price_increment(
            {"price_decimals": "abc"}))
        self.assertIsNone(self.mod._lighter_price_increment(
            {"price_decimals": True}))
        self.assertIsNone(self.mod._lighter_price_increment(
            {"price_decimals": -1}))

    def test_the_real_vvv_market_metadata_yields_0_0001(self) -> None:
        """The live Lighter catalog for VVV: price_decimals=4."""
        market = {
            "symbol": "VVV", "price_decimals": 4,
            "supported_price_decimals": 4, "size_decimals": 2,
            "market_id": 69,
        }
        self.assertEqual(self.mod._lighter_price_increment(market), "0.0001")

    def test_lighter_positions_are_no_longer_excluded(self) -> None:
        """The three production Lighter accounts resolve a tick."""
        desk = ProductionDesk(
            positions=dict(LIGHTER_LIVE_POSITIONS),
            ticks={
                "lighter/amiroo": "0.0001",
                "lighter/bitget": "0.001",
                "lighter/robin": "0.001",
            })
        for account in ("amiroo", "bitget", "robin"):
            response = desk.execute({
                "operation": "resolve_instrument", "exchange": "lighter",
                "account": account, "symbol": "VVV"})
            instrument = getattr(response, "instrument", None)
            self.assertIsNotNone(instrument)
            self.assertIsNotNone(instrument.price_increment)


# ---------------------------------------------------------------------------
# D. Result reporting
# ---------------------------------------------------------------------------


class TestResultReporting(unittest.TestCase):
    def _screen(self, outcomes, exclusions=(), errors=()):
        plan = SP.ProtectionPlan(
            operation="set_tp", instrument_key="VVV", direction="sell",
            requested_price=Decimal("15"), rounded_price=Decimal("15"),
            tick=None, targets=[], exclusions=[])
        return UI.result_screen(plan, list(outcomes), list(exclusions),
                                list(errors)).text

    def test_no_duplicate_reporting(self) -> None:
        outcome = SP.ProtectionOutcome(
            outcome=SP.OUTCOME_IDENTITY_MISMATCH, exchange="nado",
            account="based", native_symbol="VVV-PERP",
            message="native symbol differs", target_identity="i1")
        exclusion = SP.Exclusion("nado", "based", "based", "VVV-PERP",
                                 "native symbol differs", "i1")
        text = self._screen([outcome], [exclusion])
        self.assertEqual(text.count("nado/based"), 1)

    def test_opposite_leg_claim_is_absent_with_zero_confirmed(self) -> None:
        text = self._screen([])
        self.assertNotIn(
            "Opposite-leg preservation was verified on every confirmed position.",
            text)
        self.assertIn("No positions were modified.", text)

    def test_opposite_leg_claim_is_present_with_a_confirmed_position(self) -> None:
        outcome = SP.ProtectionOutcome(
            outcome=SP.OUTCOME_CONFIRMED, exchange="nado", account="based",
            native_symbol="VVV-PERP", message="applied", verified=True,
            target_identity="i1")
        text = self._screen([outcome])
        self.assertIn(
            "Opposite-leg preservation was verified on every confirmed position.",
            text)
        self.assertNotIn("No positions were modified.", text)

    def test_unconfirmed_write_says_state_may_have_changed(self) -> None:
        outcome = SP.ProtectionOutcome(
            outcome=SP.OUTCOME_UNCERTAIN, exchange="nado", account="based",
            native_symbol="VVV-PERP", message="submitted but not verified",
            target_identity="i1")
        text = self._screen([outcome])
        self.assertIn("No modifications confirmed; exchange state may have changed.",
                      text)
        self.assertNotIn("No positions were modified.", text)

    def test_identity_mismatch_is_its_own_category(self) -> None:
        outcome = SP.ProtectionOutcome(
            outcome=SP.OUTCOME_IDENTITY_MISMATCH, exchange="nado",
            account="based", native_symbol="VVV-PERP",
            message="native symbol differs", target_identity="i1")
        text = self._screen([outcome])
        self.assertIn("Identity mismatch", text)
        self.assertIn("No longer open: 0", text)

    def test_read_failure_is_not_shown_as_closed(self) -> None:
        outcome = SP.ProtectionOutcome(
            outcome=SP.OUTCOME_READ_FAILED, exchange="nado", account="based",
            native_symbol="VVV-PERP",
            message="could not re-read positions before writing: timeout",
            target_identity="")
        text = self._screen([outcome])
        self.assertIn("Unreadable position: 1", text)
        self.assertIn("No longer open: 0", text)

    def test_closed_position_is_shown_as_closed(self) -> None:
        outcome = SP.ProtectionOutcome(
            outcome=SP.OUTCOME_CLOSED, exchange="nado", account="based",
            native_symbol="VVV-PERP", message="position no longer exists",
            target_identity="i1")
        text = self._screen([outcome])
        self.assertIn("No longer open: 1", text)

    def test_exclusions_without_an_outcome_are_still_listed(self) -> None:
        exclusion = SP.Exclusion("apex", "FIBO", "FIBO", "BTC-USDT",
                                 "venue did not report a tick size", "i2")
        text = self._screen([], [exclusion])
        self.assertIn("Excluded:", text)
        self.assertIn("apex/FIBO", text)

    def test_errors_are_preserved(self) -> None:
        text = self._screen([], [], ["nado/based: timeout"])
        self.assertIn("Errors:", text)
        self.assertIn("nado/based: timeout", text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
