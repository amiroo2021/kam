"""Test-only network guard for the plugins/trade test suite.

WHY THIS EXISTS
---------------
The Arcus cancellation tests in ``test_phase1.py`` mocked
``_submit_cancel_all``, but the agent no longer calls that path: since
``93c7108`` it cancels exact order ids through ``_submit_batch_cancel``
(``POST /v1/batchCancelOrders``). With the stale mock the real
``_submit_batch_cancel`` ran and issued a LIVE HTTPS POST to Arcus from the
test process. It failed on the fake test wallet ("address not on access
whitelist"), so nothing was ever cancelled -- but an automated regression
test must never be able to reach a real exchange API at all.

This guard makes that impossible: while the trade test suite runs, any
outbound TCP connection to a NON-loopback address raises
``NetworkBlockedByTestGuard`` instead of leaving the host.

LOOPBACK STAYS ALLOWED ON PURPOSE
---------------------------------
Three test modules (``test_webtrade2_chart_contract``,
``test_webtrade2_phase2``, ``test_read_market_data_migration_phase_abc``)
drive a local HTTP server on 127.0.0.1 and talk to it over loopback. Those
are local fixtures, not exchange APIs, so loopback is permitted.

WHAT THIS DOES NOT DO
---------------------
- It does not change any production module, agent or execution path.
- It does not block DNS resolution, only outbound connections.
- It does not protect the production HERMES_HOME: see
  ``_isolate_production_state`` below, which redirects ``HERMES_HOME`` so a
  test can neither read production credentials nor write a production
  journal.

GUARD IS OPT-OUT PER TEST
-------------------------
A test that legitimately needs a non-loopback socket can request an
exemption with the ``allow_test_network`` marker. Nothing in the current
suite uses it.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# One-time session bootstrap (runs at conftest import, before test modules)
# ---------------------------------------------------------------------------
_EDITABLE_FINDER_MARKERS = (
    "__editable___hermes_agent_0_20_0_finder",
    "__editable___hermes_agent",
)

# 1. Strip the editable-install path hook so `plugins.*` resolves from
#    sys.path (repo) rather than the installed tree under
#    /usr/local/lib/hermes-agent/plugins/...
sys.path_hooks[:] = [
    h
    for h in sys.path_hooks
    if not any(marker in repr(h) for marker in _EDITABLE_FINDER_MARKERS)
]

# 2. Put the repo root first on sys.path.
_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent.parent.parent  # .../kam
_repo = str(_REPO_ROOT)
if _repo in sys.path:
    sys.path.remove(_repo)
sys.path.insert(0, _repo)

# 3. Drop any plugins.trade.* (and bare plugins, if it was the installed
#    namespace) already cached so the first real import loads from the repo.
for _key in list(sys.modules):
    if _key == "plugins" or _key.startswith("plugins."):
        if (
            _key == "plugins"
            or _key == "plugins.trade"
            or _key.startswith("plugins.trade.")
        ):
            if not _key.startswith("plugins.trade.tests"):
                sys.modules.pop(_key, None)

# 4. Snapshot host env that other modules must not permanently steal.
_SESSION_HERMES_HOME = os.environ.get("HERMES_HOME")
_SESSION_LIGHTER_ENV = {
    k: v for k, v in os.environ.items() if k.startswith("LIGHTER_")
}

# Synthetic offline Lighter account used by test_lighter_send_tx_batch.
# Ensure these exist even if a later module briefly clears LIGHTER_*.
_LIGHTER_RH_STUBS = {
    "LIGHTER_RH_CHAIN": "ROBINHOOD",
    "LIGHTER_RH_ACCOUNT_INDEX": "42",
    "LIGHTER_RH_APIKEY_INDEX": "7",
    "LIGHTER_RH_PUBLIC_KEY": "0x" + "ab" * 32,
    "LIGHTER_RH_PRIVATE_KEY": "0x" + "cd" * 32,
}
for _k, _v in _LIGHTER_RH_STUBS.items():
    os.environ.setdefault(_k, _v)
    _SESSION_LIGHTER_ENV.setdefault(_k, _v)


# ---------------------------------------------------------------------------
# Network guard: block outbound TCP to anything that is not loopback
# ---------------------------------------------------------------------------
class NetworkBlockedByTestGuard(RuntimeError):
    """Raised when a test tries to open a non-loopback outbound connection."""


_ALLOW_TEST_NETWORK = False


def _is_loopback(address: object) -> bool:
    """True when *address* is a loopback endpoint (host string, not a port)."""
    if isinstance(address, (tuple, list)) and address:
        host = address[0]
    else:
        host = address
    if not isinstance(host, str):
        return False
    if host in ("localhost", "localhost.localdomain", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _guard_connect(self, address: object):
    """socket.socket.connect replacement that refuses non-loopback peers."""
    if not _ALLOW_TEST_NETWORK and not _is_loopback(address):
        raise NetworkBlockedByTestGuard(
            "Blocked by the plugins/trade test network guard: outbound "
            "connection to %r. Automated trade tests must not contact a real "
            "exchange API. Mock the agent's transport instead, or mark the "
            "test with @pytest.mark.allow_test_network if it genuinely needs "
            "an external socket." % (address,)
        )
    return _ORIGINAL_CONNECT(self, address)

def _guard_create_connection(address, *args, **kwargs):
    """socket.create_connection replacement that refuses non-loopback peers."""
    if not _ALLOW_TEST_NETWORK and not _is_loopback(address):
        raise NetworkBlockedByTestGuard(
            "Blocked by the plugins/trade test network guard: outbound "
            "connection to %r. Automated trade tests must not contact a real "
            "exchange API." % (address,)
        )
    return _ORIGINAL_CREATE_CONNECTION(address, *args, **kwargs)


_ORIGINAL_CONNECT = socket.socket.connect
_ORIGINAL_CREATE_CONNECTION = socket.create_connection

# Patch the class method (not the module attribute): urllib3 / requests build
# their sockets through `socket.socket`, so patching only the module
# attribute would NOT intercept a real connection.
socket.socket.connect = _guard_connect
socket.create_connection = _guard_create_connection


def pytest_configure(config: pytest.Config) -> None:
    """Register the opt-out marker so `--strict-markers` stays happy."""
    config.addinivalue_line(
        "markers",
        "allow_test_network: permit non-loopback outbound sockets for this test",
    )


# ---------------------------------------------------------------------------
# Production-state isolation: no production credentials, no production journals
# ---------------------------------------------------------------------------
_PRODUCTION_HERMES_HOME = Path(
    os.environ.get("HERMES_HOME", "~/.hermes")
).expanduser()

# Isolated home used by the suite. Agents resolve HERMES_HOME through
# `os.environ["HERMES_HOME"]`, so redirecting it keeps every agent away from
# the production .env (credentials) and the production journals.
#
# It lives OUTSIDE the repository tree (a temp dir) so running the suite
# never leaves an untracked directory in the work tree.
_TEST_HERMES_HOME = Path(
    tempfile.gettempdir()
) / ("kam_trade_test_home_%d" % os.getuid())

# Synthetic aliases only. Tests that pop live ``APEX_*`` / ``RAYDIUM_*``
# env vars still look up accounts from ``$HERMES_HOME/.env``. Those lookups
# must succeed WITHOUT reading production secrets — the values below are
# inert stubs, never copied from ``~/.hermes/.env``.
_TEST_ENV_STUBS = """\
# kam trade-test stubs — not production credentials
APEX_BITGET_ACCOUNTID=test-stub-account
APEX_BITGET_APIKEY=test-stub-key
APEX_BITGET_APIKEYSECRET=test-stub-secret
APEX_BITGET_APIKEYPASSPHRASE=test-stub-pass
APEX_BITGET_SEEDS=test-stub-seeds
APEX_BITGET_L2KEY=test-stub-l2
RAYDIUM_PHANTOM_ACCOUNT_ID=test-stub-account
RAYDIUM_PHANTOM_API_KEY=test-stub-key
RAYDIUM_PHANTOM_SECRET_KEY=test-stub-secret
"""


def _isolate_production_state() -> None:
    """Point HERMES_HOME at an isolated dir so tests cannot touch production.

    - production credentials in ``<HERMES_HOME>/.env`` are unreachable
    - production execution journals (e.g. ``azverse_journal/``) are unwritable
      because writes land under the isolated home
    - account discovery still works via synthetic stubs, not host secrets
    """
    try:
        _TEST_HERMES_HOME.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    env_file = _TEST_HERMES_HOME / ".env"
    try:
        env_file.write_text(_TEST_ENV_STUBS, encoding="utf-8")
    except OSError:
        return
    os.environ["HERMES_HOME"] = str(_TEST_HERMES_HOME)


_isolate_production_state()


def _reset_tradedesk_singleton() -> None:
    """Clear the process-wide TradeDesk singleton if the module is loaded."""
    mod = sys.modules.get("plugins.trade.tradedesk")
    if mod is None:
        return
    if hasattr(mod, "_default_desk"):
        mod._default_desk = None


def _reset_lighter_module_knobs() -> None:
    """Restore x_lighter_agent module-level knobs mutated by individual tests."""
    mod = sys.modules.get("plugins.trade.agents.x_lighter_agent")
    if mod is None:
        return
    if hasattr(mod, "LIGHTER_VERIFY_ATTEMPTS"):
        mod.LIGHTER_VERIFY_ATTEMPTS = 4
    for cache_name in (
        "_LIGHTER_LIMITERS",
        "_LIGHTER_AUTH_TOKEN_CACHE",
        "_LIGHTER_L2_TX_BUDGETS",
    ):
        cache = getattr(mod, cache_name, None)
        if isinstance(cache, dict):
            cache.clear()


def _reset_hyperliquid_perp_dex_cache() -> None:
    """Clear the process-wide HIP-3 perp DEX name cache between tests.

    HIP-3 discovery memoizes the perp DEX list in a module-global to avoid
    repeated network calls. Individual tests patch ``_post_info`` and expect
    deterministic reads, so any live discovery earlier in the process must not
    leak a populated cache into a later test. Resetting the cache back to its
    initial ``None`` keeps each test's own ``_post_info`` fake authoritative.
    """
    mod = sys.modules.get("plugins.trade.agents.x_hyperliquid_agent")
    if mod is None:
        return
    if hasattr(mod, "_perp_dex_names_cache"):
        setattr(mod, "_perp_dex_names_cache", None)


def _restore_session_env() -> None:
    """Re-apply session-start HERMES_HOME + LIGHTER_* after noisy tests."""
    # The session HERMES_HOME is the ISOLATED test home (see
    # _isolate_production_state), never the production one.
    os.environ["HERMES_HOME"] = str(_TEST_HERMES_HOME)

    # Ensure every session-start LIGHTER_* key is present again. Do not
    # delete keys tests may have added intentionally for the next test
    # within the same class — only fill holes.
    for key, value in _SESSION_LIGHTER_ENV.items():
        if key not in os.environ or not str(os.environ.get(key) or "").strip():
            os.environ[key] = value
    for key, value in _LIGHTER_RH_STUBS.items():
        os.environ.setdefault(key, value)


@pytest.fixture(autouse=True)
def _trade_test_isolation(request: pytest.FixtureRequest):
    """Per-test isolation that does not rebind module-level imports.

    - Resets the TradeDesk singleton so discovery state cannot leak.
    - Ensures ``plugins.trade.agents`` is importable as an attribute of
      ``plugins.trade`` (some tests do ``import plugins.trade.agents.x_...``
      after other imports of ``plugins.trade`` alone).
    - Restores Lighter agent module knobs/caches between tests.
    - Restores HERMES_HOME / LIGHTER_* holes left by other modules.
    - Keeps HERMES_HOME pointed at the isolated test home so no test can
      read production credentials or write a production journal.
    - Enforces the outbound network guard unless the test is explicitly
      marked ``allow_test_network``.
    """
    global _ALLOW_TEST_NETWORK

    _ALLOW_TEST_NETWORK = bool(request.node.get_closest_marker("allow_test_network"))
    _reset_tradedesk_singleton()
    _reset_lighter_module_knobs()
    _reset_hyperliquid_perp_dex_cache()
    _restore_session_env()
    # Attach agents submodule if plugins.trade is already loaded without it.
    pt = sys.modules.get("plugins.trade")
    if pt is not None and not hasattr(pt, "agents"):
        try:
            import importlib

            importlib.import_module("plugins.trade.agents")
        except Exception:
            pass
    yield
    _ALLOW_TEST_NETWORK = False
    _reset_lighter_module_knobs()
    _restore_session_env()
    _reset_tradedesk_singleton()
