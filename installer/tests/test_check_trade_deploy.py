"""Isolated tests for the read-only trade deployment checker.

No live services, credentials, or network.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_trade_deploy as chk  # noqa: E402


def _service(name, root, pid=10, started=1000, unit_root=None):
    return {
        "name": name,
        "pid": pid,
        "started_epoch": started,
        "runtime_root": str(root),
        "unit_runtime_root": str(unit_root or root),
    }


def _write(root: Path, rel: str, text: str, mtime: int = 500) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.touch()
    import os
    os.utime(path, (mtime, mtime))


def test_missing_runtime_file_is_reported(tmp_path):
    repo = {"plugins/trade/agents/x_demo_agent.py": b"print(1)\n"}
    root = tmp_path / "runtime"
    root.mkdir()
    report = chk.compare_trees(
        services=[_service("webtrade.service", root)],
        blobs=repo,
        overrides=[],
    )
    assert report["missing"] == [
        {"service": "webtrade.service", "path": "plugins/trade/agents/x_demo_agent.py"}
    ]
    assert report["ok"] is False


def test_hash_mismatch_is_modified_not_missing(tmp_path):
    rel = "plugins/trade/wizard.py"
    repo = {rel: b"expected\n"}
    root = tmp_path / "runtime"
    _write(root, rel, "local\n")
    report = chk.compare_trees(
        services=[_service("webtrade.service", root)],
        blobs=repo,
        overrides=[],
    )
    assert report["missing"] == []
    assert report["modified"][0]["path"] == rel
    assert report["modified"][0]["expected_sha256"] != report["modified"][0]["actual_sha256"]


def test_intentional_override_is_not_a_mismatch(tmp_path):
    rel = "plugins/trade/agents/x_demo_agent.py"
    root = tmp_path / "runtime"
    _write(root, rel, "local hotfix\n")
    report = chk.compare_trees(
        services=[_service("webtrade.service", root)],
        blobs={rel: b"github\n"},
        overrides=[{"path": rel, "reason": "documented local pin"}],
    )
    assert report["modified"] == []
    assert report["overrides"][0]["path"] == rel
    assert report["overrides"][0]["reason"] == "documented local pin"
    assert report["ok"] is True


def test_different_runtime_paths_are_compared_separately(tmp_path):
    rel = "plugins/trade/canonical.py"
    left = tmp_path / "gateway"
    right = tmp_path / "webtrade"
    _write(left, rel, "same\n")
    _write(right, rel, "other\n")
    report = chk.compare_trees(
        services=[
            _service("hermes-gateway.service", left),
            _service("webtrade.service", right),
        ],
        blobs={rel: b"same\n"},
        overrides=[],
    )
    assert {item["service"] for item in report["modified"]} == {"webtrade.service"}
    assert report["tree_differences"][0]["path"] == rel
    assert set(report["tree_differences"][0]["services"]) == {
        "hermes-gateway.service",
        "webtrade.service",
    }


def test_file_newer_than_process_start_is_restart_pending(tmp_path):
    rel = "plugins/trade/progress_formatter.py"
    root = tmp_path / "runtime"
    _write(root, rel, "current\n", mtime=2000)
    report = chk.compare_trees(
        services=[_service("hermes-gateway.service", root, started=1000)],
        blobs={rel: b"current\n"},
        overrides=[],
    )
    assert report["modified"] == []
    assert report["restart_pending"][0]["path"] == rel
    assert report["restart_pending"][0]["pid"] == 10


def test_unexpected_runtime_file_and_secret_paths_are_ignored(tmp_path):
    rel = "plugins/trade/agents/x_extra_agent.py"
    secret = "plugins/trade/.env"
    root = tmp_path / "runtime"
    _write(root, rel, "extra\n")
    _write(root, secret, "AFTERMATH_KEY=nope\n")
    report = chk.compare_trees(
        services=[_service("webtrade2.service", root)],
        blobs={},
        overrides=[],
    )
    assert report["unexpected"] == [
        {"service": "webtrade2.service", "path": rel}
    ]
    assert all(".env" not in item["path"] for item in report["unexpected"])
    rendered = chk.render_text(report)
    assert "nope" not in rendered
    assert "AFTERMATH_KEY" not in json.dumps(report)


def test_runtime_root_comes_from_process_environ_not_a_hardcoded_path():
    root = chk.runtime_root_from_environ({
        "HERMES_PYTHON_SRC_ROOT": "/actual/gateway-src",
        "PYTHONPATH": "/usr/local/lib/hermes-agent",
    })
    assert root == "/actual/gateway-src"
    web = chk.runtime_root_from_environ({
        "PYTHONPATH": "/actual/webtrade:/other",
    })
    assert web == "/actual/webtrade"


def test_gateway_without_pin_does_not_use_configured_root():
    root = chk.gateway_import_root(
        configured="/phase1",
        execstart="python -m hermes_cli.main gateway run",
        install_root="/usr/local/lib/hermes-agent",
    )
    assert root == "/usr/local/lib/hermes-agent"
    pinned = chk.gateway_import_root(
        configured="/phase1",
        execstart="python /opt/pin_trade_src.py gateway run",
        install_root="/usr/local/lib/hermes-agent",
    )
    assert pinned == "/phase1"

    report = chk.split_commits(latest="abc123", expected=None)
    assert report["latest_github"] == "abc123"
    assert report["expected_deployed"] == "unknown"
    recorded = chk.split_commits(latest="abc123", expected={"hermes-gateway.service": "def456"})
    assert recorded["expected_deployed"]["hermes-gateway.service"] == "def456"
    assert recorded["latest_github"] == "abc123"


def test_file_on_disk_is_not_a_loaded_module(tmp_path):
    root = tmp_path / "phase1"
    _write(root, "plugins/trade/wizard.py", "x = 1\n")
    report = chk.module_evidence(
        configured_root=str(root),
        reconstructed={"plugins.trade.wizard": str(root / "plugins/trade/wizard.py")},
        observed=None,
    )
    assert report["observed"] == "unknown"
    assert report["loaded"] == []
    assert report["reconstructed"]["plugins.trade.wizard"].endswith("wizard.py")
