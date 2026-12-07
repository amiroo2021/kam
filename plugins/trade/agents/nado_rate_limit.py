"""Process-wide rate limiting for the Nado venue.

Nado uses a **weight-based** limiter.  The authoritative source is
https://docs.nado.xyz/developer-resources/api/rate-limits (fetched
2026-12-07), which states:

    Nado uses a weight-based rate-limiting system across queries and
    executes.  We limit based on IP address, Wallet address, and a
    global max # of orders per subaccount per market.  These limits
    equally apply to both http requests and Websocket messages.  Limits
    are applied on a 1 minute and 10 seconds basis.

    * IP addresses have a max weight limit of 2400 per minute or 400
      every 10 seconds applied only to queries.
    * Wallet addresses have a max weight limit of 600 per minute or 100
      every 10 seconds applied only to executes.
    * Users can have up to 500 open orders per subaccount per market.
    * Orders have the following additional limits:
        - Place orders (with spot leverage): up to 600 per minute or
          100 every 10 seconds across all markets.
        - Place orders (without spot leverage): up to 30 per minute or
          5 every 10 seconds across all markets.  Orders without spot
          leverage are 20x more expensive to place due to additional
          health checks needed.
        - Order cancellations: up to 600 per minute or 100 every 10
          seconds.

Two windows therefore apply to every request, and both must be
respected: the 10 second window is the tighter one in practice, because
a burst of requests inside a single second is what trips it.

SCOPE — what the documentation does and does not say:

* The documented buckets are **per IP** (queries) and **per wallet
  address** (executes).  The documentation does NOT describe separate
  buckets for the gateway host and the trigger host, so this module does
  not invent one: every Nado request is charged to the pool for its
  *kind* (query or execute), and the host only selects the pool for
  queries (the trigger service is reached over a different hostname but
  is charged as a query, because ``POST /query`` is a read).
* The execute budget is keyed on the **wallet address**, which is the
  account OWNER.  Two aliases with the same owner therefore share one
  execute budget even though they are separate subaccounts.
* The ``place_order`` budget (30/minute, 5/10s without spot leverage) is
  an **order count**, not a weight, and is tighter than the 600/100
  weight ceiling.  It is tracked here as a separate order-count pool so
  a burst of order placements is paced independently of the weight.

This module keeps ONE shared budget for the whole process, on purpose.
Every Nado account alias talks to the same venue from the same host, so
the query budget is a single IP-wide pool no matter how many aliases are
used.

The limiter is deliberately venue-local: it knows nothing about other
exchanges and it never holds an unrelated venue's lock while it waits.
It exposes a plain ``acquire()`` that callers use *before* issuing a
request, and the caller keeps its own lock semantics untouched.

Design rules enforced here:

* a **monotonic** clock for every window — a wall-clock jump must never
  make the limiter think it has budget it does not have;
* a **configurable safety margin** is applied to the documented limits, so
  the agent stays strictly below the venue's published ceiling;
* waiting is **bounded**: a request that cannot be served inside the
  wait budget is refused rather than blocking forever;
* a **bounded backoff with jitter** is used when the venue does not
  supply a ``Retry-After``;
* an authoritative ``Retry-After`` from the venue always wins.
"""

from __future__ import annotations

import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Documented venue limits
# ---------------------------------------------------------------------------

#: Query weight ceiling per IP: 2400/minute, 400 every 10 seconds.
QUERY_WEIGHT_PER_MINUTE = 2400
QUERY_WEIGHT_PER_10S = 400

#: Execute weight ceiling per wallet: 600/minute, 100 every 10 seconds.
EXECUTE_WEIGHT_PER_MINUTE = 600
EXECUTE_WEIGHT_PER_10S = 100

#: ``place_order`` without spot leverage costs 20x because of extra health
#: checks.  Orders placed through the aggregate protection path are not
#: spot-leveraged, so this is the weight that must be reserved.
PLACE_ORDER_WEIGHT_NO_SPOT = 20

#: ``place_order`` WITHOUT spot leverage is additionally limited by an
#: ORDER COUNT (not a weight): "up to 30 per minute or 5 every 10 seconds
#: across all markets".  This is tighter than the 600/100 weight ceiling,
#: so it is tracked as its own pool.
PLACE_ORDER_COUNT_PER_MINUTE = 30
PLACE_ORDER_COUNT_PER_10S = 5

#: ``cancel_orders`` with explicit digests costs one weight per digest.
CANCEL_WEIGHT_PER_DIGEST = 1

#: Conservative safety margin: the agent only spends this fraction of the
#: documented ceiling.  Configurable through the environment.
DEFAULT_SAFETY_MARGIN = 0.5

#: Long and short window lengths, in seconds.
LONG_WINDOW_S = 60.0
SHORT_WINDOW_S = 10.0

#: Bounded backoff used when the venue supplies no ``Retry-After``.
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 30.0
BACKOFF_JITTER = 0.25

#: Maximum total time a single request may be deferred for.  Beyond this
#: the request is refused, so a stuck venue cannot block a trade forever.
MAX_DEFER_S = 120.0

#: Maximum number of attempts for a READ-ONLY request.
MAX_READ_ATTEMPTS = 3

# ---------------------------------------------------------------------------
# Weights per documented query type
# ---------------------------------------------------------------------------

#: Documented IP weight for each gateway query type.
QUERY_WEIGHTS: Dict[str, int] = {
    "status": 1,
    "contracts": 1,
    "nonces": 2,
    "order": 1,
    "orders": 2,          # plus 2 * product_ids.length
    "subaccount_info": 2,
    "isolated_positions": 10,
    "market_liquidity": 1,
    "symbols": 2,
    "all_products": 5,
    "market_prices": 1,   # plus product_ids.length
    "max_order_size": 5,
    "fee_rates": 2,
    "health_groups": 2,
    "linked_signer": 5,
    "insurance": 2,
}


def query_weight(query_type: Optional[str], *, product_count: int = 0) -> int:
    """Return the documented IP weight for one query.

    ``orders`` costs ``2 * product_ids.length`` and ``market_prices`` costs
    ``product_ids.length``; every other query type has a flat weight.
    """
    name = str(query_type or "").strip().lower()
    if name == "orders":
        return 2 * max(1, int(product_count))
    if name == "market_prices":
        return max(1, int(product_count))
    return QUERY_WEIGHTS.get(name, 1)


def _margin() -> float:
    raw = os.environ.get("NADO_RATE_LIMIT_SAFETY_MARGIN", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_SAFETY_MARGIN
    # Keep the margin inside (0, 1]: a margin of 1 means "use the whole
    # documented ceiling", anything above that would exceed it.
    if value <= 0.0:
        return DEFAULT_SAFETY_MARGIN
    return min(1.0, value)


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


@dataclass
class _Window:
    """One sliding window of consumed weight."""

    length_s: float
    limit: float
    #: ``(monotonic_timestamp, weight)`` pairs, oldest first.
    entries: List[Tuple[float, int]] = field(default_factory=list)

    def prune(self, now: float) -> None:
        cutoff = now - self.length_s
        if self.entries and self.entries[0][0] <= cutoff:
            self.entries = [e for e in self.entries if e[0] > cutoff]

    def used(self, now: float) -> float:
        self.prune(now)
        return float(sum(w for _t, w in self.entries))

    def add(self, now: float, weight: int) -> None:
        self.entries.append((now, int(weight)))

    def admits(self, weight: int) -> bool:
        """Can a request of ``weight`` EVER fit in this window?

        A single request can be heavier than the window limit (the venue
        allows a 2400-weight query against a 400-weight/10s window).  Such
        a request can never be admitted, so it must be refused rather than
        issued and rejected by the venue.
        """
        return int(weight) <= self.limit

    def wait_time(self, now: float, weight: int) -> float:
        """Seconds until ``weight`` fits in this window.

        Returns ``0.0`` when it already fits.

        A request that can never fit is reported by :meth:`admits`; this
        method assumes the request is admissible.
        """
        self.prune(now)
        used = self.used(now)
        if used + weight <= self.limit:
            return 0.0
        need = used + weight - self.limit
        freed = 0.0
        for ts, w in self.entries:
            freed += w
            if freed >= need:
                return max(0.0, ts + self.length_s - now)
        # Not enough weight is released by expiring SOME entries: the
        # window must empty completely.
        if not self.entries:
            return 0.0
        last_ts = self.entries[-1][0]
        return max(0.0, last_ts + self.length_s - now)


class RateLimitExceeded(RuntimeError):
    """Raised when a request cannot be served within the wait budget."""


class NadoRateLimiter:
    """The shared Nado budget for this process.

    One instance owns:

    * a **shared query budget** — Nado keys query weight on the IP
      address, so every alias in this process spends from the same pool;
    * a **per-wallet execute budget** — Nado keys execute weight on the
      wallet address, and each alias is its own wallet.

    The limiter never sleeps while holding a lock that belongs to another
    venue: it is a pure Nado component and callers keep their own venue
    lock semantics.
    """

    def __init__(
        self,
        *,
        safety_margin: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
        sleeper: Optional[Callable[[float], None]] = None,
        jitter: Optional[Callable[[float], float]] = None,
    ) -> None:
        self._margin = _margin() if safety_margin is None else float(safety_margin)
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._jitter = jitter or (lambda _x: random.uniform(0.0, BACKOFF_JITTER))
        self._guard = threading.Lock()
        # The query budget is keyed by IP ADDRESS.  Every Nado alias —
        # gateway or trigger — is reached from the same host address, so
        # they all spend ONE IP-wide query pool.  The documentation does
        # not describe a separate bucket for the trigger hostname, so one
        # is not invented here.
        self._query_pools: Dict[str, List[_Window]] = {}
        # Execute pools, keyed by wallet (the alias owner).
        self._execute_pools: Dict[str, List[_Window]] = {}
        # Order-count pools, keyed by wallet.  ``place_order`` without
        # spot leverage is limited by an ORDER COUNT (30/minute,
        # 5/10s) that is tighter than the weight ceiling.
        self._order_count_pools: Dict[str, List[_Window]] = {}
        #: When the venue supplies a ``Retry-After``, the whole budget is
        #: held back for that long before ANY further request is issued.
        self._blocked_until: Dict[str, float] = {}
        self._stats: Dict[str, int] = {
            "queries": 0,
            "executes": 0,
            "query_weight": 0,
            "execute_weight": 0,
            "deferred": 0,
            "refused": 0,
            "retry_after_honoured": 0,
            "backoff_used": 0,
            "place_orders": 0,
        }

    # -- introspection ----------------------------------------------------

    @property
    def stats(self) -> Dict[str, int]:
        with self._guard:
            return dict(self._stats)

    def reset(self) -> None:
        """Clear all accounting.  Used by tests."""
        with self._guard:
            self._query_pools.clear()
            self._execute_pools.clear()
            self._order_count_pools.clear()
            self._blocked_until.clear()
            for key in self._stats:
                self._stats[key] = 0

    # -- internals --------------------------------------------------------

    def _order_count_pool(self, key: str) -> List[_Window]:
        pools = self._order_count_pools.get(key)
        if pools is None:
            margin = self._margin
            pools = [
                _Window(LONG_WINDOW_S, PLACE_ORDER_COUNT_PER_MINUTE * margin),
                _Window(SHORT_WINDOW_S, PLACE_ORDER_COUNT_PER_10S * margin),
            ]
            self._order_count_pools[key] = pools
        return pools

    def acquire_order_count(self, *, key: str, host: str = "gateway") -> None:
        """Reserve ONE order placement in the per-wallet order-count pool.

        ``place_order`` without spot leverage is limited to 30 per minute
        or 5 every 10 seconds across all markets.  That is an order
        COUNT, tighter than the weight ceiling, so it is tracked
        separately.
        """
        started = self._clock()
        while True:
            with self._guard:
                wait = self._blocked_for(host)
                pools = self._order_count_pool(key)
                now = self._clock()
                for pool in pools:
                    wait = max(wait, pool.wait_time(now, 1))
                if wait <= 0.0:
                    for pool in pools:
                        pool.add(now, 1)
                    self._stats["place_orders"] += 1
                    return
                if (now - started) + wait > MAX_DEFER_S:
                    self._stats["refused"] += 1
                    raise RateLimitExceeded(
                        "Nado rate limit: order placement cannot be served "
                        "within %.0fs (venue is throttling)" % MAX_DEFER_S
                    )
                self._stats["deferred"] += 1
            self._sleep(min(wait, MAX_DEFER_S))

    def _pools(self, kind: str, key: str) -> List[_Window]:
        if kind == "query":
            # ONE IP-wide query pool.  The key is the host, but the pool
            # is deliberately shared: the venue documents a single
            # per-IP query budget and does not describe a separate
            # bucket for the trigger hostname.
            key = "ip"
        store = self._query_pools if kind == "query" else self._execute_pools
        pools = store.get(key)
        if pools is None:
            margin = self._margin
            if kind == "query":
                pools = [
                    _Window(LONG_WINDOW_S, QUERY_WEIGHT_PER_MINUTE * margin),
                    _Window(SHORT_WINDOW_S, QUERY_WEIGHT_PER_10S * margin),
                ]
            else:
                pools = [
                    _Window(LONG_WINDOW_S, EXECUTE_WEIGHT_PER_MINUTE * margin),
                    _Window(SHORT_WINDOW_S, EXECUTE_WEIGHT_PER_10S * margin),
                ]
            store[key] = pools
        return pools

    def _blocked_for(self, key: str) -> float:
        until = self._blocked_until.get(key, 0.0)
        now = self._clock()
        return max(0.0, until - now)

    # -- public API -------------------------------------------------------

    def note_retry_after(self, host: str, seconds: float) -> None:
        """Hold every request for ``host`` back for ``seconds``.

        The venue's ``Retry-After`` is authoritative and always wins over
        the computed backoff.
        """
        try:
            delay = float(seconds)
        except (TypeError, ValueError):
            return
        if delay <= 0:
            return
        with self._guard:
            now = self._clock()
            self._blocked_until[host] = max(self._blocked_until.get(host, 0.0), now + delay)
            self._stats["retry_after_honoured"] += 1

    def backoff_seconds(self, attempt: int) -> float:
        """Bounded exponential backoff with jitter, in seconds."""
        raw = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** max(0, attempt - 1)))
        return raw + self._jitter(raw)

    def acquire(
        self,
        *,
        kind: str,
        key: str,
        weight: int,
        host: str = "gateway",
    ) -> None:
        """Reserve budget for one request, waiting if necessary.

        ``kind`` is ``"query"`` or ``"execute"``; ``key`` identifies the
        budget pool (the host for queries, the wallet for executes).
        """
        weight = max(1, int(weight))
        started = self._clock()
        while True:
            with self._guard:
                blocked = self._blocked_for(host)
                pools = self._pools(kind, key)
                now = self._clock()
                wait = blocked
                for pool in pools:
                    if not pool.admits(weight):
                        # The request is heavier than the window it would
                        # be charged to, so it can NEVER be admitted on
                        # that window.  It is refused instead of being sent
                        # and rejected by the venue.
                        self._stats["refused"] += 1
                        raise RateLimitExceeded(
                            "Nado rate limit: %s %s of weight %d exceeds the "
                            "venue's own limit for this window"
                            % (kind, key, weight)
                        )
                    wait = max(wait, pool.wait_time(now, weight))
                if wait <= 0.0:
                    for pool in pools:
                        pool.add(now, weight)
                    if kind == "query":
                        self._stats["queries"] += 1
                        self._stats["query_weight"] += weight
                    else:
                        self._stats["executes"] += 1
                        self._stats["execute_weight"] += weight
                    return
                elapsed = now - started
                if elapsed + wait > MAX_DEFER_S:
                    self._stats["refused"] += 1
                    raise RateLimitExceeded(
                        "Nado rate limit: %s %s of weight %d cannot be served "
                        "within %.0fs (venue is throttling)"
                        % (kind, key, weight, MAX_DEFER_S)
                    )
                self._stats["deferred"] += 1
            # Sleep OUTSIDE the lock so other callers can plan.
            self._sleep(min(wait, MAX_DEFER_S))

    def consume(
        self,
        *,
        kind: str,
        key: str,
        weight: int,
        host: str = "gateway",
    ) -> None:
        """Record a request that was issued without a prior reservation.

        Used when a request is made outside the limiter's own accounting
        path but must still be charged to the budget.
        """
        weight = max(1, int(weight))
        with self._guard:
            now = self._clock()
            for pool in self._pools(kind, key):
                pool.add(now, weight)
            if kind == "query":
                self._stats["queries"] += 1
                self._stats["query_weight"] += weight
            else:
                self._stats["executes"] += 1
                self._stats["execute_weight"] += weight


#: The process-wide instance.  Every Nado account alias shares it.
LIMITER = NadoRateLimiter()


__all__ = [
    "LIMITER",
    "NadoRateLimiter",
    "RateLimitExceeded",
    "QUERY_WEIGHTS",
    "QUERY_WEIGHT_PER_MINUTE",
    "QUERY_WEIGHT_PER_10S",
    "EXECUTE_WEIGHT_PER_MINUTE",
    "EXECUTE_WEIGHT_PER_10S",
    "PLACE_ORDER_WEIGHT_NO_SPOT",
    "CANCEL_WEIGHT_PER_DIGEST",
    "DEFAULT_SAFETY_MARGIN",
    "LONG_WINDOW_S",
    "SHORT_WINDOW_S",
    "BACKOFF_BASE_S",
    "BACKOFF_CAP_S",
    "MAX_DEFER_S",
    "MAX_READ_ATTEMPTS",
    "query_weight",
]
