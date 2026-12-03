"""Offline regression tests for the Lighter ladder event-loop fix.

Live failure (BTC sell ladder, 100 orders, Half Gaussian, account
``amiroo``)::

    Lighter SignerClient initialization failed: no running event loop
    (LIGHTER_ERROR)

Root cause
----------
``_execute_ladder`` is a SYNCHRONOUS function that built the SDK's
``SignerClient`` directly in the caller's thread.  The SDK creates an
``aiohttp.ClientSession`` in ``SignerClient.__init__``, and aiohttp needs a
live event loop at construction AND at use — so construction outside a loop
raises ``RuntimeError: no running event loop``.

Two further defects were found while fixing it:

1. The ladder bridged EACH batch onto its own ``asyncio.run`` loop.  A
   client created on one batch's loop is bound to that loop, so the next
   batch would fail with ``Event loop is closed`` — and, worse, a fresh
   client per batch re-seeds the SDK's nonce counter from the server
   ``nextNonce`` and re-signs the same nonces.
2. The ladder's batch loop is a coroutine that mutates counters owned by
   the enclosing function (``rejected_child_count``,
   ``uncertain_child_count``, ``submitted_batch_count``, ``stop_reason``).
   Without a ``nonlocal`` declaration Python treats those names as locals
   of the coroutine, so the first ``+=`` raises ``UnboundLocalError`` and
   the ladder silently stopped after the first successful batch.

The fix
-------
A ``_LighterSignerHolder`` owns a dedicated event loop in its own worker
thread.  The client is built on THAT loop, every batch of the ladder is
submitted onto it, and it is closed on that same loop.  One client, one
loop, one consecutive nonce stream for the whole ladder.

These tests use a realistic SDK-compatible fake that creates an
``aiohttp.ClientSession`` at construction, records the loop it was built on
and REFUSES cross-loop use — so a broken binding fails loudly instead of
silently passing.

No network calls. No live orders. No signing. Purely offline.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugins.trade.agents import x_lighter_agent as lighter  # noqa: E402


CREDS = {
    "account": "amiroo",
    "chain": "ARBITRUM",
    "account_index": 3499,
    "api_key_index": 1,
    "base_url": "https://fake.example",
    "private_key": "0x" + "11" * 32,
}

CREDS_B = dict(CREDS, account="other", account_index=3500, api_key_index=2)

MARKET = {
    "market_id": 1,
    "price_decimals": 2,
    "size_decimals": 3,
    "min_base_amount": Decimal("0.001"),
}


class _FakeNonceManager:
    """Per-key nonce counter, mirroring the SDK's contract.

    Nonces are strictly ``previous + 1`` per API key, and a rollback
    decrements the counter so the next allocation reuses the nonce.
    """

    def __init__(self, start: int = 1000) -> None:
        self.nonce: dict = {}
        self._start = start
        self._locks: dict = {}

    def lock(self, key: int) -> "asyncio.Lock":
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    async def async_next_nonce(self, key: int):
        if key not in self.nonce:
            self.nonce[key] = self._start
        self.nonce[key] += 1
        return key, self.nonce[key]

    def acknowledge_failure(self, key: int) -> None:
        if key in self.nonce:
            self.nonce[key] -= 1


class _FakeSignerClient:
    """SDK-compatible fake: aiohttp session at construction, loop-bound.

    Mirrors the real ``SignerClient`` in the two ways that matter:

      1. constructing it outside a running event loop raises (the real
         SDK creates an ``aiohttp.ClientSession`` and aiohttp needs a live
         loop); and
      2. using it from a DIFFERENT loop than the one that built it raises
         (the session is bound to its creating loop).
    """

    #: SDK constants used by the agent.
    ORDER_TYPE_LIMIT = 0
    ORDER_TIME_IN_FORCE_GOOD_TILL_TIME = 2
    NIL_TRIGGER_PRICE = 0
    DEFAULT_28_DAY_ORDER_EXPIRY = -1

    instances: list = []
    ladder_clients: list = []

    @classmethod
    def reset(cls) -> None:
        cls.instances.clear()
        cls.ladder_clients.clear()

    def __init__(self, base_url=None, account_index=None, keys=None, *, fail=False):
        try:
            asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError(
                "error occurred when creating TxClient. err: no running event loop"
            ) from exc
        self._loop = asyncio.get_running_loop()
        self.nonce_manager = _FakeNonceManager()
        self.closed = False
        self.closed_on_loop = None
        self.signed: list = []
        self.send_calls: list = []
        self.fail = fail
        type(self).instances.append(self)

    def _assert_own_loop(self) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            raise RuntimeError("Event loop is closed")
        if running is not self._loop:
            raise RuntimeError(
                f"aiohttp session bound to a different loop: {self._loop} vs {running}"
            )

    # -- SDK surface ---------------------------------------------------
    def sign_create_order(self, **kwargs):
        self._assert_own_loop()
        if self not in type(self).ladder_clients:
            type(self).ladder_clients.append(self)
        nonce = kwargs.get("nonce")
        self.signed.append({
            "nonce": nonce,
            "client_order_index": kwargs.get("client_order_index"),
            "base_amount": kwargs.get("base_amount"),
            "price": kwargs.get("price"),
        })
        return 14, f"txinfo-{nonce}", f"txhash-{nonce}", None

    async def send_tx_batch(self, tx_types=None, tx_infos=None, **kwargs):
        self._assert_own_loop()
        types = list(tx_types if tx_types is not None else kwargs.get("tx_types") or [])
        infos = list(tx_infos if tx_infos is not None else kwargs.get("tx_infos") or [])
        self.send_calls.append({"types": types, "infos": infos})
        return _FakeRespSendTxBatch(tx_hashes=[f"txhash-{i}" for i in range(len(types))])

    async def close(self):
        self._assert_own_loop()
        self.closed = True
        self.closed_on_loop = asyncio.get_running_loop()


class _FakeRespSendTxBatch:
    """The SDK's ``RespSendTxBatch`` shape, as the agent reads it."""

    code = 200
    message = ""
    additional_properties: dict = {}

    def __init__(self, tx_hashes=None):
        self.tx_hash = list(tx_hashes or [])


async def _noop():
    return None


def _offline_tier_policy():
    """A non-quota-bearing tier policy, built without touching the network."""
    return lighter._LighterTierPolicy(
        tier="standard",
        tx_per_window=100_000,
        window_seconds=60.0,
        send_tx_rpm=100_000,
        quota_remaining=None,
        quota_bearing=False,
        l1_address=None,
        reason="offline test stub",
    )


def _reset() -> None:
    lighter._LIGHTER_TIER_CACHE.clear()
    lighter._LIGHTER_TIER_BUDGETS.clear()
    lighter._LIGHTER_NONCE_LEASES.clear()
    lighter._LIGHTER_LIMITERS.clear()
    lighter._LIGHTER_AUTH_TOKEN_CACHE.clear()
    _FakeSignerClient.reset()


def _user_ladder_request() -> dict:
    """The user's EXACT original ladder request."""
    return {
        "operation": "ladder",
        "exchange": "lighter",
        "account": "amiroo",
        "symbol": "BTC",
        "side": "sell",
        "distribution": "half_gaussian",
        "order_count": 100,
        "total_volume": "10",
        "start_price": "50000",
        "end_price": "70000",
    }


class _LadderHarness(unittest.TestCase):
    """Shared offline harness: mocked SDK, mocked exchange reads."""

    def setUp(self) -> None:
        _reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved_ledger = lighter.LIGHTER_QUOTA_LEDGER_DIR
        lighter.LIGHTER_QUOTA_LEDGER_DIR = Path(self._tmp.name)
        self.addCleanup(self._restore_ledger)
        self._saved_pause = lighter.LIGHTER_SEND_TX_BATCH_PAUSE_SECONDS
        lighter.LIGHTER_SEND_TX_BATCH_PAUSE_SECONDS = 0.0
        self.addCleanup(self._restore_pause)
        # The read-after-write reconciliation has a 10 s deadline by
        # design.  The mocked exchange reports no landed orders, so the
        # pass would burn the whole deadline on every test.  Shorten it
        # here; the DEADLINE itself is not what these tests exercise.
        self._saved_deadline = lighter.LIGHTER_RECONCILE_DEADLINE_SECONDS
        lighter.LIGHTER_RECONCILE_DEADLINE_SECONDS = 0.2
        self.addCleanup(self._restore_deadline)
        self._saved_backoff = lighter.LIGHTER_RECONCILE_BACKOFF_SECONDS
        lighter.LIGHTER_RECONCILE_BACKOFF_SECONDS = (0.01, 0.01, 0.01)
        self.addCleanup(self._restore_backoff)

    def _restore_ledger(self) -> None:
        lighter.LIGHTER_QUOTA_LEDGER_DIR = self._saved_ledger

    def _restore_pause(self) -> None:
        lighter.LIGHTER_SEND_TX_BATCH_PAUSE_SECONDS = self._saved_pause

    def _restore_deadline(self) -> None:
        lighter.LIGHTER_RECONCILE_DEADLINE_SECONDS = self._saved_deadline

    def _restore_backoff(self) -> None:
        lighter.LIGHTER_RECONCILE_BACKOFF_SECONDS = self._saved_backoff

    def _patch(self, target, *args, **kwargs):
        p = mock.patch.object(lighter, target, *args, **kwargs)
        p.start()
        self.addCleanup(p.stop)
        return p

    def install_mocks(self, creds: dict = None, active_orders=None):
        creds = creds or CREDS
        self._patch("_lookup_credentials", mock.Mock(return_value=dict(creds)))
        self._patch("_resolve_market", mock.Mock(return_value=dict(MARKET)))
        self._patch(
            "_fetch_active_orders",
            mock.Mock(return_value=list(active_orders or [])),
        )
        self._patch("_mint_auth_token_cached", mock.Mock(return_value="t"))
        self._patch(
            "_build_signer_client",
            mock.Mock(side_effect=lambda c: _FakeSignerClient()),
        )
        self._patch(
            "_open_lighter_ladder_ws",
            mock.AsyncMock(side_effect=lighter._LighterWsUnavailable("test")),
        )
        self._patch(
            "_get_lighter_tier_budget",
            mock.Mock(
                return_value=lighter._LighterTierBudget(
                    safe_limit=10_000_000, window_seconds=60.0
                )
            ),
        )
        # The tier policy probes the exchange over the network; stub it so
        # these tests are fully offline and fast.
        self._patch(
            "_get_lighter_tier_policy",
            mock.Mock(return_value=_offline_tier_policy()),
        )


class SignerClientLifecycleTests(_LadderHarness):
    """The SignerClient must be built, used and closed on ONE loop."""

    def test_client_cannot_be_built_outside_a_running_loop(self):
        """The SDK's own failure mode is reproduced by the fake."""
        with self.assertRaises(RuntimeError) as ctx:
            _FakeSignerClient()
        self.assertIn("no running event loop", str(ctx.exception))

    def test_holder_builds_client_on_its_owning_loop(self):
        self._patch(
            "_build_signer_client",
            mock.Mock(side_effect=lambda c: _FakeSignerClient()),
        )
        holder = lighter._LighterSignerHolder(dict(CREDS))
        self.addCleanup(holder.close)

        async def _build():
            return holder.client

        client = holder.run(_build)
        self.assertIsNotNone(client)
        self.assertIs(client._loop, holder.loop)
        self.assertTrue(holder.loop.is_running())

    def test_holder_refuses_to_build_on_a_foreign_loop(self):
        self._patch(
            "_build_signer_client",
            mock.Mock(side_effect=lambda c: _FakeSignerClient()),
        )
        holder = lighter._LighterSignerHolder(dict(CREDS))
        self.addCleanup(holder.close)
        holder.run(lambda: _noop())

        async def _foreign():
            # A DIFFERENT running loop must not be allowed to build it.
            return holder.client

        async def _drive():
            with self.assertRaises(RuntimeError):
                await _foreign()

        asyncio.run(_drive())

    def test_holder_closes_client_on_its_owning_loop(self):
        self._patch(
            "_build_signer_client",
            mock.Mock(side_effect=lambda c: _FakeSignerClient()),
        )
        holder = lighter._LighterSignerHolder(dict(CREDS))
        self.addCleanup(holder.close)

        async def _build():
            return holder.client

        client = holder.run(_build)
        holder.close()
        self.assertTrue(client.closed)
        self.assertIs(client.closed_on_loop, client._loop)
        self.assertIsNone(holder.client_or_none)

    def test_holder_close_is_idempotent(self):
        holder = lighter._LighterSignerHolder(dict(CREDS))
        holder.run(lambda: _noop())
        holder.close()
        holder.close()
        self.assertTrue(holder._closed)

    def test_holder_close_without_a_client_is_safe(self):
        holder = lighter._LighterSignerHolder(dict(CREDS))
        holder.close()
        self.assertIsNone(holder.client_or_none)


class LadderMultiBatchTests(_LadderHarness):
    """The ladder must run EVERY batch on ONE loop with ONE client."""

    def test_user_ladder_executes_all_seven_batches(self):
        """100 orders / 10 BTC -> batches 15 x 6 + 10, one client."""
        self.install_mocks()
        resp = lighter.execute(_user_ladder_request())
        lad = resp.ladder
        self.assertEqual(lad.requested_order_count, 100)
        self.assertEqual(lad.submitted_order_count, 100)
        self.assertEqual(lad.batch_count, 7)
        self.assertEqual(lad.accepted_child_count, 100)
        self.assertEqual(lad.rejected_child_count, 0)
        self.assertEqual(lad.uncertain_child_count, 0)
        self.assertEqual(lad.not_attempted_child_count, 0)
        self.assertEqual(len(lad.batches), 7)
        self.assertEqual(
            [b["submitted"] for b in lad.batches], [15, 15, 15, 15, 15, 15, 10]
        )

    def test_exactly_one_client_is_used_for_the_whole_ladder(self):
        self.install_mocks()
        lighter.execute(_user_ladder_request())
        self.assertEqual(len(_FakeSignerClient.instances), 1)
        client = _FakeSignerClient.instances[0]
        self.assertEqual(len(client.signed), 100)

    def test_nonces_are_consecutive_across_batches(self):
        self.install_mocks()
        resp = lighter.execute(_user_ladder_request())
        nonces = []
        for batch in resp.ladder.batches:
            nonces.extend(batch["nonces"])
        self.assertEqual(len(nonces), 100)
        self.assertEqual(nonces, list(range(1001, 1101)))

    def test_client_order_indices_are_unique(self):
        self.install_mocks()
        resp = lighter.execute(_user_ladder_request())
        indices = []
        for batch in resp.ladder.batches:
            indices.extend(batch["client_order_indices"])
        self.assertEqual(len(indices), 100)
        self.assertEqual(len(set(indices)), 100)

    def test_client_is_closed_on_the_same_loop_it_was_built_on(self):
        self.install_mocks()
        lighter.execute(_user_ladder_request())
        client = _FakeSignerClient.instances[0]
        self.assertTrue(client.closed)
        self.assertIs(client.closed_on_loop, client._loop)

    def test_no_cross_loop_use(self):
        """Every sign/close happened on the client's own loop."""
        self.install_mocks()
        lighter.execute(_user_ladder_request())
        client = _FakeSignerClient.instances[0]
        # The fake raises on cross-loop use, so reaching here proves it.
        self.assertEqual(len(client.signed), 100)
        self.assertTrue(client.closed)

    def test_repeated_ladders_each_get_their_own_client(self):
        self.install_mocks()
        lighter.execute(_user_ladder_request())
        lighter.execute(_user_ladder_request())
        self.assertEqual(len(_FakeSignerClient.instances), 2)
        for client in _FakeSignerClient.instances:
            self.assertTrue(client.closed)
            self.assertEqual(len(client.signed), 100)

    def test_concurrent_ladders_on_different_accounts(self):
        """Two accounts at once must not share a client or a nonce stream."""
        creds_by_account = {CREDS["account"]: CREDS, CREDS_B["account"]: CREDS_B}

        def lookup(account):
            return dict(creds_by_account[account])

        self._patch("_lookup_credentials", mock.Mock(side_effect=lookup))
        self._patch("_resolve_market", mock.Mock(return_value=dict(MARKET)))
        self._patch("_fetch_active_orders", mock.Mock(return_value=[]))
        self._patch("_mint_auth_token_cached", mock.Mock(return_value="t"))
        self._patch(
            "_build_signer_client",
            mock.Mock(side_effect=lambda c: _FakeSignerClient()),
        )
        self._patch(
            "_open_lighter_ladder_ws",
            mock.AsyncMock(side_effect=lighter._LighterWsUnavailable("test")),
        )
        self._patch(
            "_get_lighter_tier_budget",
            mock.Mock(
                return_value=lighter._LighterTierBudget(
                    safe_limit=10_000_000, window_seconds=60.0
                )
            ),
        )
        self._patch(
            "_get_lighter_tier_policy",
            mock.Mock(return_value=_offline_tier_policy()),
        )

        results = {}
        errors = []

        def _run(name):
            try:
                req = _user_ladder_request()
                req["account"] = name
                results[name] = lighter.execute(req)
            except Exception as exc:  # noqa: BLE001
                errors.append((name, exc))

        threads = [
            threading.Thread(target=_run, args=(CREDS["account"],)),
            threading.Thread(target=_run, args=(CREDS_B["account"],)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=180)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        for name, resp in results.items():
            self.assertEqual(resp.ladder.submitted_order_count, 100, name)
        self.assertEqual(len(_FakeSignerClient.instances), 2)
        for client in _FakeSignerClient.instances:
            self.assertTrue(client.closed)


class LadderCallerContextTests(_LadderHarness):
    """The ladder must work from any calling context."""

    def test_runs_from_a_plain_sync_thread(self):
        self.install_mocks()
        result = {}

        def _run():
            result["resp"] = lighter.execute(_user_ladder_request())

        t = threading.Thread(target=_run, name="sync-caller")
        t.start()
        t.join(timeout=180)
        self.assertEqual(result["resp"].ladder.submitted_order_count, 100)

    def test_runs_when_the_caller_already_has_a_running_loop(self):
        """The Hermes/Telegram gateway calls from inside its own loop."""
        self.install_mocks()
        result = {}

        async def _drive():
            result["resp"] = await asyncio.to_thread(
                lighter.execute, _user_ladder_request()
            )

        asyncio.run(_drive())
        self.assertEqual(result["resp"].ladder.submitted_order_count, 100)
        self.assertEqual(len(_FakeSignerClient.instances), 1)
        self.assertTrue(_FakeSignerClient.instances[0].closed)

    def test_runs_directly_inside_a_running_loop(self):
        """Calling ``execute`` from inside a running loop must not deadlock."""
        self.install_mocks()
        result = {}
        errors = []

        async def _drive():
            try:
                result["resp"] = lighter.execute(_user_ladder_request())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        asyncio.run(_drive())
        self.assertEqual(errors, [])
        self.assertEqual(result["resp"].ladder.submitted_order_count, 100)


class LadderFailurePathTests(_LadderHarness):
    """Partial failures must stop the ladder WITHOUT lying about it."""

    def test_rate_limit_stops_the_ladder_and_keeps_earlier_batches(self):
        self.install_mocks()
        state = {"n": 0}
        orig = lighter._submit_send_tx_batch_async

        async def seam(**kw):
            state["n"] += 1
            if state["n"] == 3:
                return {
                    "outcome": lighter._LADDER_BATCH_OUTCOME_RATE_LIMITED,
                    "tx_hashes": [],
                    "submitted_count": len(kw["children"]),
                    "accepted_count": 0,
                    "rejected_count": 0,
                    "unknown_count": 0,
                    "api_code": 23000,
                    "api_message": "Too Many Requests",
                    "raw_response": None,
                    "nonces": [],
                    "child_to_tx_hash": {},
                    "per_tx": [],
                }
            return await orig(**kw)

        self._patch("_submit_send_tx_batch_async", side_effect=seam)
        resp = lighter.execute(_user_ladder_request())
        lad = resp.ladder
        self.assertEqual(state["n"], 3)
        self.assertEqual(lad.batch_count, 3)
        self.assertEqual(lad.accepted_child_count, 30)
        self.assertEqual(lad.not_attempted_child_count, 55)
        self.assertNotEqual(lad.status, "complete")

    def test_ambiguous_response_does_not_duplicate_orders(self):
        """An ambiguous batch stops the ladder; no batch is re-sent."""
        self.install_mocks()
        state = {"n": 0}
        sizes = []
        orig = lighter._submit_send_tx_batch_async

        async def seam(**kw):
            state["n"] += 1
            sizes.append(len(kw["children"]))
            if state["n"] == 2:
                return {
                    "outcome": lighter._LADDER_BATCH_OUTCOME_AMBIGUOUS,
                    "tx_hashes": [],
                    "submitted_count": len(kw["children"]),
                    "accepted_count": 0,
                    "rejected_count": 0,
                    "unknown_count": len(kw["children"]),
                    "api_code": None,
                    "api_message": "transport exception",
                    "raw_response": None,
                    "nonces": [],
                    "child_to_tx_hash": {},
                    "per_tx": [
                        {
                            "index": i,
                            "client_order_index": int(ci),
                            "status": lighter._LIGHTER_PER_TX_UNKNOWN,
                            "tx_hash": None,
                            "reason": "ambiguous",
                        }
                        for i, ci in enumerate(kw["client_order_indices"])
                    ],
                }
            return await orig(**kw)

        self._patch("_submit_send_tx_batch_async", side_effect=seam)
        resp = lighter.execute(_user_ladder_request())
        lad = resp.ladder
        # Exactly two batches were attempted — the ambiguous one was not
        # retried and no later batch was sent.
        self.assertEqual(state["n"], 2)
        self.assertEqual(sizes, [15, 15])
        self.assertEqual(lad.uncertain_child_count, 15)
        self.assertNotEqual(lad.status, "complete")

    def test_partial_batch_failure_keeps_earlier_accepted_children(self):
        self.install_mocks()
        state = {"n": 0}
        orig = lighter._submit_send_tx_batch_async

        async def seam(**kw):
            state["n"] += 1
            if state["n"] == 2:
                res = dict(await orig(**kw))
                res["per_tx"] = [
                    dict(p, status=lighter._LIGHTER_PER_TX_API_REJECTED)
                    for p in res["per_tx"]
                ]
                res["accepted_count"] = 0
                res["rejected_count"] = len(kw["children"])
                return res
            return await orig(**kw)

        self._patch("_submit_send_tx_batch_async", side_effect=seam)
        resp = lighter.execute(_user_ladder_request())
        lad = resp.ladder
        self.assertEqual(state["n"], 2)
        self.assertEqual(lad.accepted_child_count, 15)
        self.assertEqual(lad.rejected_child_count, 15)

    def test_client_is_closed_even_when_a_batch_fails(self):
        self.install_mocks()

        async def seam(**kw):
            raise RuntimeError("boom")

        self._patch("_submit_send_tx_batch_async", side_effect=seam)
        resp = lighter.execute(_user_ladder_request())
        self.assertIsNotNone(resp)
        self.assertEqual(len(_FakeSignerClient.instances), 1)
        self.assertTrue(_FakeSignerClient.instances[0].closed)


class OtherOperationTests(_LadderHarness):
    """The other Lighter operations must be unaffected by the fix.

    Each of these operations either needs no signing client at all
    (read-only) or must build one on a live loop.  A regression in the
    event-loop handling would show up here as a ``no running event loop``
    or ``Event loop is closed`` error.
    """

    def test_read_only_balance_needs_no_signer_client(self):
        self.install_mocks()
        resp = lighter.execute({"operation": "balance", "account": "amiroo"})
        self.assertIsNotNone(resp)
        # A read-only query must NOT allocate a signing client.
        self.assertEqual(len(_FakeSignerClient.instances), 0)

    def test_read_only_positions_orders_needs_no_signer_client(self):
        self.install_mocks()
        resp = lighter.execute(
            {"operation": "positions_orders", "account": "amiroo"}
        )
        self.assertIsNotNone(resp)
        self.assertEqual(len(_FakeSignerClient.instances), 0)

    def test_unknown_operation_is_rejected_cleanly(self):
        self.install_mocks()
        resp = lighter.execute({"operation": "nope", "account": "amiroo"})
        self.assertFalse(resp.success)

    def test_missing_account_is_rejected_cleanly(self):
        self.install_mocks()
        resp = lighter.execute({"operation": "ladder"})
        self.assertFalse(resp.success)

    def test_new_order_fails_cleanly_without_a_market(self):
        """A bad new-order request must return a failure, never raise."""
        self.install_mocks()
        resp = lighter.execute(
            {
                "operation": "new_order",
                "account": "amiroo",
                "symbol": "BTC",
                "side": "buy",
                "quantity": "1",
            }
        )
        self.assertIsNotNone(resp)
        self.assertFalse(resp.success)

    def test_cancel_order_group_fails_cleanly_without_orders(self):
        self.install_mocks()
        resp = lighter.execute(
            {
                "operation": "cancel_order_group",
                "account": "amiroo",
                "symbol": "BTC",
            }
        )
        self.assertIsNotNone(resp)

    def test_set_tp_and_set_sl_fail_cleanly(self):
        self.install_mocks()
        for op in ("set_tp", "set_sl"):
            resp = lighter.execute(
                {
                    "operation": op,
                    "account": "amiroo",
                    "symbol": "BTC",
                    "price": "60000",
                }
            )
            self.assertIsNotNone(resp, op)

    def test_close_position_fails_cleanly(self):
        self.install_mocks()
        resp = lighter.execute(
            {
                "operation": "close_position",
                "account": "amiroo",
                "symbol": "BTC",
            }
        )
        self.assertIsNotNone(resp)

    def test_positions_management_fails_cleanly(self):
        self.install_mocks()
        resp = lighter.execute(
            {
                "operation": "positions_management",
                "account": "amiroo",
                "symbol": "BTC",
            }
        )
        self.assertIsNotNone(resp)

    def test_every_operation_name_is_reachable(self):
        """The dispatcher must not have lost an operation."""
        self.install_mocks()
        ops = [
            "balance",
            "positions_orders",
            "positions_management",
            "set_tp",
            "set_sl",
            "close_position",
            "new_order",
            "ladder",
            "cancel_order_group",
            "resolve_instrument",
            "list_instruments",
            "market_price",
            "candles",
            "position_state",
            "get_order_state",
            "get_order_state_by_client_id",
            "market_constraints",
            "cancel_order",
            "get_tickers",
        ]
        for op in ops:
            resp = lighter.execute({"operation": op, "account": "amiroo"})
            self.assertIsNotNone(resp, op)
            # NOT_IMPLEMENTED would mean the dispatcher lost the branch.
            self.assertNotEqual(
                getattr(resp, "code", None), "NOT_IMPLEMENTED", op
            )


class WebSocketTransportTests(_LadderHarness):
    """The WS transport must work on the holder's owning loop too.

    ``_LighterWsSession`` owns its OWN event loop and hops every
    ``send``/``recv`` onto it (``_await_on_owner``), so using it from
    the holder's loop is safe by design.  These tests prove the ladder
    works over WS and that the WS session is closed.
    """

    class _FakeWsSession:
        """Minimal stand-in for ``_LighterWsSession``."""

        instances: list = []

        def __init__(self, credentials):
            self.credentials = credentials
            self.sent: list = []
            self.closed = False
            type(self).instances.append(self)

        async def send(self, payload):
            self.sent.append(payload)

        async def recv(self, timeout=None):
            # The WS ack must carry ONE tx hash per submitted child, so
            # the agent can classify every child as API_ACCEPTED. The
            # agent sends 50 children per WS batch.
            return json.dumps(
                {
                    "code": 200,
                    "message": "",
                    "data": {"tx_hash": [f"wshash-{i}" for i in range(50)]},
                }
            )

        async def close(self):
            self.closed = True

    def setUp(self) -> None:
        super().setUp()
        type(self)._FakeWsSession.instances.clear()

    def test_ladder_over_ws_uses_the_holder_loop(self):
        self.install_mocks()
        p = mock.patch.object(
            lighter._LighterWsSession,
            "open",
            mock.Mock(side_effect=lambda c: self._FakeWsSession(c)),
        )
        p.start()
        self.addCleanup(p.stop)
        resp = lighter.execute(_user_ladder_request())
        lad = resp.ladder
        # Over WS the protocol allows 50 txs per batch, so 100 orders
        # become TWO batches of 50 (not the REST 15-per-batch split).
        self.assertEqual(lad.batch_count, 2)
        self.assertEqual(
            [b["submitted"] for b in lad.batches], [50, 50]
        )
        self.assertEqual(lad.submitted_order_count, 100)
        # Every batch used the SAME client on the SAME loop.
        self.assertEqual(len(_FakeSignerClient.instances), 1)
        client = _FakeSignerClient.instances[0]
        self.assertTrue(client.closed)
        self.assertIs(client.closed_on_loop, client._loop)
        # The WS session was used and closed.
        self.assertEqual(len(type(self)._FakeWsSession.instances), 1)
        ws = type(self)._FakeWsSession.instances[0]
        self.assertTrue(ws.sent)
        self.assertTrue(ws.closed)


if __name__ == "__main__":
    unittest.main()
