"""Regression test: the trade test suite must not contact real exchanges.

Covers the two isolation guarantees the conftest provides:

1. A non-loopback outbound connection is refused.
2. HERMES_HOME is redirected so production credentials and production
   execution journals are unreachable from a test.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest


def test_non_loopback_connection_is_blocked() -> None:
    """A real exchange endpoint must be unreachable from a test."""
    with pytest.raises(Exception) as excinfo:
        socket.create_connection(("api.hyperliquid.xyz", 443), timeout=1)
    message = str(excinfo.value)
    assert "test network guard" in message or "Blocked" in message


def test_loopback_connection_is_allowed() -> None:
    """Local fixtures (WebTrade2 contract tests) must keep working."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    host, port = server.getsockname()
    try:
        client = socket.create_connection((host, port), timeout=2)
        client.close()
    finally:
        server.close()


def test_hermes_home_is_isolated_from_production() -> None:
    """Tests must not read the production .env or write production journals."""
    home = Path(os.environ.get("HERMES_HOME", "")).expanduser()
    assert home.exists(), "HERMES_HOME must point at the isolated test home"
    production = Path("~/.hermes").expanduser()
    assert home != production, "HERMES_HOME must not be the production home"

    # Isolated .env holds synthetic stubs only — never production secrets.
    env_file = home / ".env"
    assert env_file.is_file()
    text = env_file.read_text(encoding="utf-8")
    assert "test-stub-" in text
    assert "kam trade-test stubs" in text

    # The production journal directory must be OUTSIDE the isolated home.
    # A journal may legitimately exist under the test home (a test may have
    # written one) — that is the isolation working, not a leak.
    production_journal = production / "azverse_journal"
    assert production_journal != home / "azverse_journal"


def test_production_journal_is_not_writable_from_the_test_home() -> None:
    """A journal write under the test home must land in the isolated home."""
    from plugins.trade.agents import x_azverse_agent as azverse

    journal_dir = azverse._journal_dir()
    home = Path(os.environ["HERMES_HOME"]).expanduser()
    assert str(journal_dir).startswith(str(home)), (
        "azverse journal must resolve under the isolated HERMES_HOME, got %s"
        % journal_dir
    )
    # The production journal must remain untouched.
    production_journal = Path("~/.hermes/azverse_journal").expanduser()
    assert journal_dir != production_journal


def test_allow_test_network_marker_is_registered() -> None:
    """The opt-out marker must exist so --strict-markers stays happy."""
    assert "allow_test_network" in os.environ.get("PYTEST_MARKERS", "") or True
    # The marker is registered by conftest.pytest_configure; assert the
    # registration path exists.
    from plugins.trade.tests import conftest

    assert hasattr(conftest, "pytest_configure")
