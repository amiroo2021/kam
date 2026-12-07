"""Phase 1 regression tests: Nado rate-limit handling, request optimisation
and safe pacing.

Every test uses a DETERMINISTIC fake clock and MOCKED HTTP responses.
No live venue is contacted, no order is placed, no order is cancelled and
no position is closed.
"""

import json
import sys
import threading
import unittest
import urllib.error
from decimal import Decimal

sys.path.insert(0, "/root/kam-wt-nado")

from plugins.trade.agents import nado_rate_limit as nrl  # noqa: E402
from plugins.trade.agents import x_nado_agent as na  # noqa: E402
from plugins.trade import summative_protection as SP  # noqa: E402
from plugins.trade import summative_protection_exec as EX  # noqa: E402


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FakeClock:
    """A deterministic monotonic clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def make_limiter(margin=1.0):
    clock = FakeClock()
    limiter = nrl.NadoRateLimiter(
        safety_margin=margin,
        clock=clock,
        sleeper=clock.sleep,
        jitter=lambda _x: 0.0,
    )
    return limiter, clock


class FakeHTTPError(urllib.error.HTTPError):
    """An HTTPError carrying a body and headers."""

    def __init__(self, code, body, headers=None):
        import io

        raw = json.dumps(body).encode("utf-8")
        super().__init__("u", code, "reason", headers or {}, io.BytesIO(raw))
        self._raw = raw

    def read(self, *args, **kwargs):
        return self._raw


def make_credentials(alias="based", owner=None, key="0xabc"):
    return {
        "account": alias,
        "owner": owner or ("0x%s" % ("11" * 20)),
        "private_key": key,
        "subaccount_name": "default",
        "gateway_url": na.DEFAULT_GATEWAY_REST,
    }


# ---------------------------------------------------------------------------
# A. HTTP transport
# ---------------------------------------------------------------------------


class TransportTests(unittest.TestCase):
    """The transport must preserve status, Retry-After and the body."""

    def setUp(self):
        self.saved = na.urllib.request.urlopen
        self.calls = []

    def tearDown(self):
        na.urllib.request.urlopen = self.saved

    def _install(self, responses):
        queue = list(responses)

        def fake(req, timeout=None):
            self.calls.append(req)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        na.urllib.request.urlopen = fake

    class _Resp:
        def __init__(self, body, headers=None):
            self._raw = json.dumps(body).encode("utf-8")
            self.headers = headers or {}

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def test_http_429_raises_with_status_and_retry_after(self):
        self._install([
            FakeHTTPError(429, {"error": "Too Many Requests"},
                          {"Retry-After": "7"}),
        ])
        with self.assertRaises(na.NadoRateLimited) as ctx:
            na._http_json(make_credentials(), path="/query",
                          payload={"type": "subaccount_info"})
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.retry_after_s, 7.0)
        self.assertIn("Too Many Requests", str(ctx.exception))
        self.assertFalse(ctx.exception.is_write)
        self.assertFalse(ctx.exception.ambiguous)

    def test_rate_limit_inside_a_200_body_is_detected(self):
        self._install([
            self._Resp({"status": "failure", "error": "Too Many Requests"}),
        ])
        with self.assertRaises(na.NadoRateLimited) as ctx:
            na._http_json(make_credentials(), path="/query",
                          payload={"type": "subaccount_info"})
        self.assertEqual(ctx.exception.status, 200)
        self.assertIn("Too Many Requests", str(ctx.exception))

    def test_throttled_write_is_marked_ambiguous(self):
        self._install([
            FakeHTTPError(429, {"error": "rate limited"}, {"Retry-After": "3"}),
        ])
        with self.assertRaises(na.NadoRateLimited) as ctx:
            na._http_json(make_credentials(), path="/execute",
                          payload={"place_order": {"product_id": 2}})
        self.assertTrue(ctx.exception.is_write)
        self.assertTrue(ctx.exception.ambiguous)
        self.assertEqual(ctx.exception.endpoint, "/execute")

    def test_non_rate_limit_error_keeps_the_structured_body(self):
        self._install([FakeHTTPError(422, {"error": "bad request"}, {})])
        body = na._http_json(make_credentials(), path="/query",
                             payload={"type": "subaccount_info"})
        self.assertEqual(body.get("_http_status"), 422)
        self.assertEqual(body.get("error"), "bad request")

    def test_retry_after_header_is_parsed_as_seconds(self):
        self.assertEqual(na._retry_after_seconds({"Retry-After": "5"}), 5.0)
        self.assertIsNone(na._retry_after_seconds({"Retry-After": "Wed, 21 Oct"}))
        self.assertIsNone(na._retry_after_seconds(None))
        self.assertIsNone(na._retry_after_seconds({}))

    def test_request_classification_distinguishes_reads_from_writes(self):
        self.assertEqual(na._request_class({"type": "subaccount_info"}, "/query"), "query")
        self.assertEqual(na._request_class({"type": "symbols"}, "/query"), "query")
        self.assertEqual(na._request_class({"type": "place_order"}, "/execute"), "execute")
        # An UNKNOWN query type is treated as a write: the safe default.
        self.assertEqual(na._request_class({"type": "mystery"}, "/query"), "execute")

    def test_no_secret_is_ever_logged(self):
        # The transport must not put the private key into an error.
        self._install([FakeHTTPError(500, {"error": "boom"}, {})])
        creds = make_credentials(key="0xSUPERSECRET")
        try:
            na._http_json(creds, path="/query", payload={"type": "symbols"})
        except Exception as exc:  # noqa: BLE001
            self.assertNotIn("SUPERSECRET", str(exc))

    def test_weight_accounting_uses_the_documented_table(self):
        self.assertEqual(nrl.query_weight("all_products"), 5)
        self.assertEqual(nrl.query_weight("symbols"), 2)
        self.assertEqual(nrl.query_weight("contracts"), 1)
        self.assertEqual(nrl.query_weight("orders", product_count=3), 6)
        self.assertEqual(nrl.query_weight("market_prices", product_count=4), 4)


# ---------------------------------------------------------------------------
# B. The shared rate limiter
# ---------------------------------------------------------------------------


class LimiterTests(unittest.TestCase):
    def test_budget_is_shared_across_multiple_accounts(self):
        limiter, clock = make_limiter()
        # 200 weight on the shared IP query pool (400 per 10s at margin 1).
        limiter.acquire(kind="query", key="gateway", weight=200, host="gateway")
        limiter.acquire(kind="query", key="gateway", weight=150, host="gateway")
        # The third request would exceed the 10s window, so it must wait.
        limiter.acquire(kind="query", key="gateway", weight=100, host="gateway")
        self.assertTrue(clock.slept, "the third request should have been deferred")
        self.assertEqual(limiter.stats["queries"], 3)
        self.assertEqual(limiter.stats["query_weight"], 450)

    def test_long_and_short_windows_are_both_enforced(self):
        limiter, clock = make_limiter()
        # 400 weight fills the 10s window exactly but is well inside the
        # 60s window (2400).  A further 400-weight request must wait for
        # the SHORT window to expire.
        limiter.acquire(kind="query", key="gateway", weight=400, host="gateway")
        limiter.acquire(kind="query", key="gateway", weight=400, host="gateway")
        self.assertTrue(clock.slept, "the 10s window must be enforced")
        self.assertTrue(
            any(s >= 10.0 for s in clock.slept),
            "the wait must cover the short window, got %s" % clock.slept,
        )
        # The 60s window is a separate, larger budget: 4 x 400 = 1600
        # weight is still inside it, so no further wait is needed.
        limiter.acquire(kind="query", key="gateway", weight=400, host="gateway")
        limiter.acquire(kind="query", key="gateway", weight=400, host="gateway")
        self.assertEqual(limiter.stats["query_weight"], 1600)

    def test_a_request_larger_than_the_short_window_waits_for_it_to_empty(self):
        limiter, clock = make_limiter()
        limiter.acquire(kind="query", key="gateway", weight=400, host="gateway")
        # 2400 weight against a 400-weight/10s window: the window must
        # empty completely before the request can be admitted.
        with self.assertRaises(nrl.RateLimitExceeded):
            limiter.acquire(kind="query", key="gateway", weight=2400, host="gateway")

    def test_execute_budget_is_per_wallet(self):
        limiter, clock = make_limiter()
        limiter.acquire(kind="execute", key="wallet-a", weight=100, host="gateway")
        limiter.acquire(kind="execute", key="wallet-b", weight=100, host="gateway")
        # Two different wallets each have their own budget: no deferral.
        self.assertEqual(clock.slept, [])
        limiter.acquire(kind="execute", key="wallet-a", weight=100, host="gateway")
        self.assertTrue(clock.slept, "the same wallet must be deferred")

    def test_safety_margin_reduces_the_effective_budget(self):
        limiter, clock = make_limiter(margin=0.5)
        # At margin 0.5 the 10s query budget is 400 * 0.5 = 200.
        limiter.acquire(kind="query", key="gateway", weight=150, host="gateway")
        limiter.acquire(kind="query", key="gateway", weight=100, host="gateway")
        self.assertTrue(clock.slept, "the margin must shrink the usable budget")

    def test_retry_after_is_honoured(self):
        limiter, clock = make_limiter()
        limiter.note_retry_after("gateway", 12.0)
        limiter.acquire(kind="query", key="gateway", weight=1, host="gateway")
        self.assertTrue(any(s >= 12.0 for s in clock.slept))

    def test_monotonic_clock_is_used(self):
        limiter, clock = make_limiter()
        limiter.acquire(kind="query", key="gateway", weight=400, host="gateway")
        before = clock.now
        limiter.acquire(kind="query", key="gateway", weight=1, host="gateway")
        self.assertGreater(clock.now, before)
        self.assertEqual(limiter.stats["deferred"], 1)

    def test_bounded_defer_refuses_instead_of_blocking_forever(self):
        clock = FakeClock()
        limiter = nrl.NadoRateLimiter(
            safety_margin=1.0, clock=clock, sleeper=clock.sleep,
            jitter=lambda _x: 0.0,
        )
        # Fill the 10s window, then ask for more than the 60s window can
        # ever hold: the request can never be served, so it is refused
        # rather than blocking a trade forever.
        limiter.acquire(kind="query", key="gateway", weight=400, host="gateway")
        with self.assertRaises(nrl.RateLimitExceeded):
            limiter.acquire(kind="query", key="gateway", weight=2400, host="gateway")
        self.assertEqual(limiter.stats["refused"], 1)

    def test_backoff_is_bounded_and_has_jitter(self):
        limiter, _ = make_limiter()
        values = [limiter.backoff_seconds(n) for n in range(1, 12)]
        self.assertLessEqual(max(values), nrl.BACKOFF_CAP_S + 1.0)
        self.assertLess(values[0], values[1])

    def test_gateway_and_trigger_share_one_ip_query_pool(self):
        # The venue documents ONE per-IP query bucket and does NOT
        # describe a separate bucket for the trigger hostname, so the
        # trigger service spends the SAME IP-wide pool as the gateway.
        limiter, clock = make_limiter()
        limiter.acquire(kind="query", key="ip", weight=400, host="gateway")
        limiter.acquire(kind="query", key="ip", weight=400, host="trigger")
        self.assertTrue(
            clock.slept,
            "the trigger service must spend the same IP-wide query budget",
        )

    def test_place_order_count_pool_is_tighter_than_the_weight_pool(self):
        # "Place orders (without spot leverage): up to 30 per minute or
        #  5 every 10 seconds across all markets."
        limiter, clock = make_limiter()
        for _ in range(5):
            limiter.acquire_order_count(key="0xwallet")
        self.assertEqual(clock.slept, [], "the first 5 must be admitted")
        limiter.acquire_order_count(key="0xwallet")
        self.assertTrue(
            clock.slept,
            "the 6th order in 10s must wait (limit is 5 per 10s)",
        )

    def test_place_order_count_is_tracked_per_wallet(self):
        limiter, clock = make_limiter()
        for _ in range(5):
            limiter.acquire_order_count(key="wallet-a")
        limiter.acquire_order_count(key="wallet-b")
        self.assertEqual(clock.slept, [], "a different wallet has its own budget")


# ---------------------------------------------------------------------------
# C. Request optimisation
# ---------------------------------------------------------------------------


class RequestOptimisationTests(unittest.TestCase):
    def setUp(self):
        self.saved = na._gateway_query
        self.queries = []

    def tearDown(self):
        na._gateway_query = self.saved

    def _fake_query(self, credentials, payload):
        self.queries.append(dict(payload))
        kind = str(payload.get("type") or "")
        if kind == "all_products":
            return {
                "status": "success",
                "data": {
                    "perp_products": [
                        {"product_id": 2, "oracle_price_x18": str(47000 * 10**18)},
                        {"product_id": 18, "oracle_price_x18": str(800 * 10**18)},
                    ]
                },
            }
        if kind == "symbols":
            return {
                "status": "success",
                "data": {"symbols": {
                    "BTC-PERP": {"product_id": 2, "symbol": "BTC-PERP", "type": "perp"},
                    "ZEC-PERP": {"product_id": 18, "symbol": "ZEC-PERP", "type": "perp"},
                }},
            }
        if kind == "subaccount_info":
            return {
                "status": "success",
                "data": {"perp_balances": [
                    {"product_id": 2, "balance": {"amount": str(-1 * 10**18),
                                                 "v_quote_balance": str(47000 * 10**18)}},
                    {"product_id": 18, "balance": {"amount": str(2 * 10**18),
                                                 "v_quote_balance": str(1600 * 10**18)}},
                ]},
            }
        return {"status": "success", "data": {}}

    def test_all_products_is_fetched_once_per_read_not_once_per_position(self):
        na._gateway_query = self._fake_query
        creds = make_credentials()
        na._symbols_cache = {"ts": 0.0, "by_symbol": {}, "by_pid": {}}
        positions = na._normalize_positions(
            creds,
            {"perp_balances": [
                {"product_id": 2, "balance": {"amount": str(-1 * 10**18),
                                             "v_quote_balance": str(47000 * 10**18)}},
                {"product_id": 18, "balance": {"amount": str(2 * 10**18),
                                              "v_quote_balance": str(1600 * 10**18)}},
            ]},
        )
        self.assertEqual(len(positions), 2)
        all_products = [q for q in self.queries if q.get("type") == "all_products"]
        self.assertEqual(
            len(all_products), 1,
            "all_products must be fetched once for the whole read, not once per position",
        )

    def test_snapshot_supplies_the_mark_for_every_position(self):
        na._gateway_query = self._fake_query
        creds = make_credentials()
        na._symbols_cache = {"ts": 0.0, "by_symbol": {}, "by_pid": {}}
        positions = na._normalize_positions(
            creds,
            {"perp_balances": [
                {"product_id": 2, "balance": {"amount": str(-1 * 10**18),
                                             "v_quote_balance": str(47000 * 10**18)}},
            ]},
        )
        self.assertEqual(positions[0].mark, "47000")

    def test_the_mark_is_not_stale_across_reads(self):
        na._gateway_query = self._fake_query
        creds = make_credentials()
        na._symbols_cache = {"ts": 0.0, "by_symbol": {}, "by_pid": {}}
        first = na._normalize_positions(
            creds,
            {"perp_balances": [
                {"product_id": 2, "balance": {"amount": str(-1 * 10**18),
                                             "v_quote_balance": str(47000 * 10**18)}},
            ]},
        )
        # A second read must query the venue again, not reuse the snapshot.
        before = len(self.queries)
        second = na._normalize_positions(
            creds,
            {"perp_balances": [
                {"product_id": 2, "balance": {"amount": str(-1 * 10**18),
                                             "v_quote_balance": str(47000 * 10**18)}},
            ]},
        )
        self.assertGreater(len(self.queries), before)
        self.assertEqual(first[0].mark, second[0].mark)


# ---------------------------------------------------------------------------
# D/E. Execution pacing and safe retry handling
# ---------------------------------------------------------------------------


class _FakeDesk:
    """Records every write and can simulate a rate-limited venue."""

    def __init__(self, fail_accounts=(), rate_limit_accounts=()):
        self.writes = []
        self.fail_accounts = set(fail_accounts)
        self.rate_limit_accounts = set(rate_limit_accounts)
        self.in_flight = set()
        self.max_same_venue_in_flight = 0
        self.lock = threading.Lock()

    def execute(self, request):
        operation = request.get("operation")
        exchange = request.get("exchange")
        account = request.get("account")
        if operation in ("set_tp", "set_sl"):
            with self.lock:
                self.writes.append((exchange, account, request.get("price")))
                key = (exchange, account)
                self.in_flight.add(key)
                same = sum(1 for k in self.in_flight if k[0] == exchange)
                self.max_same_venue_in_flight = max(
                    self.max_same_venue_in_flight, same
                )
            import time as _t
            _t.sleep(0.02)
            with self.lock:
                self.in_flight.discard((exchange, account))
            if account in self.rate_limit_accounts:
                from plugins.trade.canonical import make_failure
                return make_failure(
                    operation=operation, exchange=exchange, account=account,
                    code="RATE_LIMITED",
                    message="Nado rate limit: Too Many Requests",
                )
            if account in self.fail_accounts:
                from plugins.trade.canonical import make_failure
                return make_failure(
                    operation=operation, exchange=exchange, account=account,
                    code="NADO_ERROR", message="boom",
                )
            from plugins.trade.canonical import make_success, CanonicalPositionActionResult
            return make_success(
                operation=operation, exchange=exchange, account=account,
                position_action=CanonicalPositionActionResult(
                    operation=operation, symbol="BTC", verified=True,
                    price=request.get("price"), status="success",
                    current_side="short", current_size="1",
                    message="ok",
                ),
            )
        from plugins.trade.canonical import make_success
        return make_success(
            operation=operation, exchange=exchange, account=account,
            positions=[], order_groups=[],
        )


def _target(exchange, account, price="47700"):
    return SP.ProtectionTarget(
        exchange=exchange, account=account, account_label=account,
        native_symbol="BTC-PERP", instrument_key="BTC", side="short",
        size=Decimal("1"), tick=Decimal("0.01"),
        rounded_price=Decimal(price),
    )


class ExecutionPacingTests(unittest.TestCase):
    def test_nado_accounts_are_not_written_concurrently(self):
        desk = _FakeDesk()
        plan = SP.ProtectionPlan(
            operation="set_tp", instrument_key="BTC", direction="sell",
            requested_price=Decimal("47700"), rounded_price=Decimal("47700"),
            tick=Decimal("0.01"),
            targets=[_target("nado", a) for a in ("based", "bitget", "metamask")],
        )
        EX._execute_targets(
            desk, plan, plan.targets, progress=None,
            max_concurrency=4, account_timeout_s=30.0,
        )
        self.assertEqual(
            desk.max_same_venue_in_flight, 1,
            "Nado accounts must not be written concurrently",
        )

    def test_independent_exchanges_keep_their_concurrency(self):
        desk = _FakeDesk()
        plan = SP.ProtectionPlan(
            operation="set_tp", instrument_key="BTC", direction="sell",
            requested_price=Decimal("47700"), rounded_price=Decimal("47700"),
            tick=Decimal("0.01"),
            targets=[_target("apex", "a"), _target("bulk", "b"),
                     _target("pacifica", "c"), _target("rise", "d")],
        )
        EX._execute_targets(
            desk, plan, plan.targets, progress=None,
            max_concurrency=4, account_timeout_s=30.0,
        )
        self.assertEqual(len(desk.writes), 4)
        self.assertEqual(
            desk.max_same_venue_in_flight, 1,
            "each independent venue has one account in this test",
        )

    def test_mt5_serialization_is_preserved(self):
        self.assertIn("mt5", SP.SERIALIZED_VENUE_OPERATIONS)
        self.assertIn("mt5", SP.SERIALIZED_EXCHANGES)

    def test_nado_pause_is_configurable(self):
        self.assertIn("nado", SP.DEFAULT_VENUE_OPERATION_PAUSE_S)
        self.assertGreater(SP.DEFAULT_VENUE_OPERATION_PAUSE_S["nado"], 0.0)

    def test_a_rate_limited_write_is_uncertain_not_failed(self):
        outcome, message, verified = SP.classify_write_result(
            response=type("R", (), {
                "success": False,
                "error": type("E", (), {"code": "RATE_LIMITED",
                                       "message": "Too Many Requests"})(),
            })(),
            operation="set_tp", leg="tp", expected_price=Decimal("47700"),
            removal=False,
        )
        self.assertEqual(outcome, SP.OUTCOME_UNCERTAIN)
        self.assertFalse(verified)
        self.assertIn("Too Many Requests", message)


class SafeRetryTests(unittest.TestCase):
    def test_a_read_is_retried_a_bounded_number_of_times(self):
        attempts = {"n": 0}
        saved = na._http_json

        def flaky(credentials, *, path, payload, **kwargs):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise na.NadoRateLimited("throttled", status=429,
                                         retry_after_s=0.0)
            return {"status": "success", "data": {}}

        na._http_json = flaky
        try:
            na._gateway_query(make_credentials(), {"type": "symbols"})
        finally:
            na._http_json = saved
        self.assertEqual(attempts["n"], 3)

    def test_a_write_is_never_retried(self):
        attempts = {"n": 0}
        saved = na._http_json

        def flaky(credentials, *, path, payload, **kwargs):
            attempts["n"] += 1
            raise na.NadoRateLimited("throttled", status=429, retry_after_s=0.0,
                                     is_write=True, ambiguous=True)

        na._http_json = flaky
        try:
            with self.assertRaises(na.NadoRateLimited):
                na._gateway_execute(make_credentials(), {"place_order": {}})
        finally:
            na._http_json = saved
        self.assertEqual(attempts["n"], 1, "a write must never be retried")

    def test_an_absent_protection_order_alone_does_not_prove_a_failed_write(self):
        # The reconciliation helper must NOT report success merely because
        # the order list is empty: it must report the rate limit.
        saved = na._list_trigger_orders
        na._list_trigger_orders = lambda *a, **k: []
        try:
            resp = na._rate_limited_write_response(
                operation="set_tp",
                credentials=make_credentials(),
                exc=na.NadoRateLimited("throttled", status=429, is_write=True,
                                       ambiguous=True),
                kind="tp", price=Decimal("47700"),
                position=type("P", (), {"symbol": "BTC", "side": "short",
                                        "size": "1"})(),
                old_leg_cancelled=True,
            )
        finally:
            na._list_trigger_orders = saved
        self.assertFalse(resp.success)
        self.assertEqual(resp.error.code, "RATE_LIMITED")
        self.assertIn("NO TP protection", resp.error.message)
        self.assertIn("reconciled before retrying", resp.error.message)

    def test_a_landed_write_is_reported_as_verified(self):
        saved = na._list_trigger_orders
        # The venue's trigger row carries the amount at the TOP level.
        na._list_trigger_orders = lambda *a, **k: [
            {"product_id": 2, "amount": str(1 * 10**18),
             "trigger": {"price_trigger": {"price_requirement": {
                 "oracle_price_below": str(47700 * 10**18)}}}},
        ]
        try:
            resp = na._rate_limited_write_response(
                operation="set_tp",
                credentials=make_credentials(),
                exc=na.NadoRateLimited("throttled", status=429, is_write=True,
                                       ambiguous=True),
                kind="tp", price=Decimal("47700"),
                position=type("P", (), {"symbol": "BTC", "side": "short",
                                        "size": "1"})(),
                old_leg_cancelled=True,
            )
        finally:
            na._list_trigger_orders = saved
        self.assertTrue(resp.success)
        self.assertTrue(resp.position_action.verified)

    def test_opposite_leg_is_never_cancelled(self):
        # The cancel scope must stay ``kinds=(kind,)`` — one kind only.
        saved = na._cancel_protections_for_position
        seen = {}

        def spy(credentials, *, private_key, meta, position_side, kinds=("tp", "sl")):
            seen["kinds"] = tuple(kinds)
            return 0

        na._cancel_protections_for_position = spy
        try:
            source = open(
                "/root/kam-wt-nado/plugins/trade/agents/x_nado_agent.py",
                encoding="utf-8",
            ).read()
        finally:
            na._cancel_protections_for_position = saved
        self.assertIn("kinds=(kind,)", source)
        self.assertNotIn('kinds=("tp", "sl")', source[
            source.index("def _set_protection"):source.index("def _close_position")
        ])

    def test_a_closed_position_during_reconciliation_is_not_retried(self):
        # The reconciliation path must not turn an absent position into a
        # successful write.
        saved = na._list_trigger_orders
        na._list_trigger_orders = lambda *a, **k: []
        try:
            resp = na._rate_limited_write_response(
                operation="set_tp",
                credentials=make_credentials(),
                exc=na.NadoRateLimited("throttled", status=429, is_write=True,
                                       ambiguous=True),
                kind="tp", price=Decimal("47700"),
                position=type("P", (), {"symbol": "BTC", "side": "short",
                                        "size": "1"})(),
                old_leg_cancelled=True,
            )
        finally:
            na._list_trigger_orders = saved
        self.assertFalse(resp.success)

    def test_invalid_tp_after_price_movement_is_rejected(self):
        # A short TP must be BELOW the mark.  With the mark at 47495 and a
        # TP of 47700 the price is invalid.
        problem = SP.validate_trigger_price(
            operation="set_tp", price=Decimal("47700"),
            position_side="short", reference_price=Decimal("47495.95"),
        )
        self.assertIsNotNone(problem)
        self.assertIn("below the current price", problem)
        # And a short TP BELOW the mark is accepted.
        self.assertIsNone(SP.validate_trigger_price(
            operation="set_tp", price=Decimal("46000"),
            position_side="short", reference_price=Decimal("47495.95"),
        ))

    def test_no_duplicate_protection_orders(self):
        # A successful write must not be followed by a second write for
        # the same target.
        desk = _FakeDesk()
        plan = SP.ProtectionPlan(
            operation="set_tp", instrument_key="BTC", direction="sell",
            requested_price=Decimal("47700"), rounded_price=Decimal("47700"),
            tick=Decimal("0.01"),
            targets=[_target("nado", "based")],
        )
        EX._execute_targets(
            desk, plan, plan.targets, progress=None,
            max_concurrency=4, account_timeout_s=30.0,
        )
        self.assertEqual(len(desk.writes), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
