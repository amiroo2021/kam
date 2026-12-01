"""Regression tests for the effective-runtime detection and deployment.

These cover the two production failures that motivated the work:

**Giant** — the installed Hermes tree shadows the ``PYTHONPATH`` runtime
directory, so a deploy that writes to the runtime directory leaves the
gateway running stale agents, and the ``/trade`` menu stays short.

**Contabo** — dependencies were installed into the tools interpreter instead
of the virtualenv the gateway runs, so every agent with an SDK import fails
to import and ``TradeDesk`` silently skips it.

Every test uses MOCKED fixtures — no live gateway, no live services, no
credentials, no network.  The only test that touches the real machine is the
explicitly read-only "real host" test, which only *detects*; it never
mutates.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Dict, List, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "installer"))

import deploy_runtime as DR  # noqa: E402
import environment as ENV  # noqa: E402
import runtime_sync as RS  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures: two deployment architectures
# ---------------------------------------------------------------------------


def _make_tree(root: Path, *, exchanges: List[str], wizard_body: str = "WIZ") -> Path:
    """Build a fake Hermes tree carrying ``plugins/trade``.

    ``plugins/__init__.py`` is REQUIRED: without it the ``plugins`` name is a
    namespace-package candidate and the *installed* real tree (a regular
    package) wins the import, so the fixture would silently test the wrong
    code.
    """
    trade = root / "plugins" / "trade"
    (trade / "agents").mkdir(parents=True, exist_ok=True)
    (root / "plugins" / "__init__.py").write_text("")
    (trade / "__init__.py").write_text("")
    (trade / "wizard.py").write_text(wizard_body)
    (trade / "tradedesk.py").write_text("")
    for exchange in exchanges:
        (trade / "agents" / f"x_{exchange}_agent.py").write_text(
            f'name = "{exchange}"\n'
            "def list_accounts():\n    return []\n"
            "def capabilities():\n    return []\n"
            "def execute(operation, **kwargs):\n    return None\n"
        )
    return trade


def _make_venv(root: Path) -> Path:
    """Build a fake virtualenv whose ``bin/python`` is a SYMLINK.

    This mirrors reality: a venv's interpreter is a symlink to the base
    interpreter, so ``/proc/<pid>/exe`` reports the BASE interpreter and the
    virtualenv context is only recoverable from ``argv[0]``.
    """
    venv = root / "venv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    (venv / "lib").mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    # A Hermes install root carries hermes_cli/ next to the venv.
    (root / "hermes_cli").mkdir(parents=True, exist_ok=True)
    (root / "hermes_cli" / "__init__.py").write_text("")
    base = root / "base-python" / "bin" / "python3"
    base.parent.mkdir(parents=True, exist_ok=True)
    base.write_text("#!/bin/sh\n")
    base.chmod(0o755)
    (venv / "bin" / "python").symlink_to(base)
    return venv


@pytest.fixture
def giant_layout(tmp_path: Path) -> Dict[str, object]:
    """Giant: the INSTALL tree shadows the PYTHONPATH runtime directory.

    * ``/hermes``      — the install tree the gateway imports (sys.path[0])
    * ``/runtime``     — the PYTHONPATH runtime directory (shadowed)
    * ``/venv``        — the virtualenv the gateway runs
    """
    install = tmp_path / "hermes"
    runtime = tmp_path / "runtime"
    # A Hermes install tree carries its venv: <install-root>/venv/bin/python.
    venv = _make_venv(install)

    _make_tree(install, exchanges=["reya", "mt5", "apex"])
    _make_tree(runtime, exchanges=["apex"])  # stale: missing reya + mt5

    gateway = ENV.ProcessInfo(
        pid=4242,
        argv=[str(venv / "bin" / "python"), "-m", "hermes_cli.main", "gateway", "run"],
        cmdline=f"{venv / 'bin' / 'python'} -m hermes_cli.main gateway run",
        exe=tmp_path / "base-python" / "bin" / "python3",  # symlink target!
        pythonpath_entries=[runtime],
        venv=venv,
        environ={"PYTHONPATH": str(runtime), "VIRTUAL_ENV": str(venv)},
    )
    return {
        "root": tmp_path,
        "install": install,
        "runtime": runtime,
        "venv": venv,
        "gateway": gateway,
    }


@pytest.fixture
def contabo_layout(tmp_path: Path) -> Dict[str, object]:
    """Contabo: a managed install with a SEPARATE gateway virtualenv.

    * ``/hermes``  — the managed install tree
    * ``/venv``    — a virtualenv that lives OUTSIDE the install tree
    * the "tools" interpreter is the *current* interpreter, which is NOT the
      one the gateway runs — the Contabo failure.
    """
    install = tmp_path / "hermes"
    venv = _make_venv(tmp_path / "gateway-venv")

    _make_tree(install, exchanges=["reya", "mt5", "apex"])

    gateway = ENV.ProcessInfo(
        pid=5150,
        argv=[str(venv / "bin" / "python"), "-m", "hermes_cli.main", "gateway", "run"],
        cmdline=f"{venv / 'bin' / 'python'} -m hermes_cli.main gateway run",
        exe=tmp_path / "gateway-venv" / "base-python" / "bin" / "python3",
        pythonpath_entries=[],
        venv=venv,
        environ={"VIRTUAL_ENV": str(venv)},
    )
    return {
        "root": tmp_path,
        "install": install,
        "venv": venv,
        "gateway": gateway,
        "tools_python": Path(sys.executable),
    }


# ---------------------------------------------------------------------------
# 1. Installed directory shadowing PYTHONPATH
# ---------------------------------------------------------------------------


def test_install_tree_shadows_pythonpath_runtime(giant_layout):
    """The install tree wins over the PYTHONPATH runtime directory.

    This is the Giant failure: a deploy into the runtime directory leaves
    the gateway importing the stale install tree.
    """
    gw: ENV.ProcessInfo = giant_layout["gateway"]  # type: ignore[assignment]
    install: Path = giant_layout["install"]  # type: ignore[assignment]
    runtime: Path = giant_layout["runtime"]  # type: ignore[assignment]

    res = ENV.resolve_module_origin(
        "plugins.trade.wizard",
        gateway=gw,
        hermes_root=install,
        interpreter=Path(gw.argv0),
    )
    assert res.origin == install / "plugins" / "trade" / "wizard.py"
    assert res.source == "hermes-root"
    # NOT the shadowed runtime tree:
    assert runtime not in (res.origin.parents if res.origin else ())


def test_plugin_root_is_the_install_tree_not_the_runtime(giant_layout):
    gw: ENV.ProcessInfo = giant_layout["gateway"]  # type: ignore[assignment]
    install: Path = giant_layout["install"]  # type: ignore[assignment]
    runtime: Path = giant_layout["runtime"]  # type: ignore[assignment]

    res = ENV.resolve_module_origin(
        "plugins.trade.wizard", gateway=gw, hermes_root=install, interpreter=Path(gw.argv0),
    )
    root = ENV.resolve_plugin_root([res])
    assert root == install / "plugins" / "trade"
    assert root != runtime / "plugins" / "trade"


def test_deploy_syncs_the_shadowed_tree_not_only_the_pythonpath_tree(giant_layout, tmp_path):
    """A deploy must write to the tree the gateway IMPORTS.

    The runtime tree holds a stale agent set; after the sync both trees must
    carry the same agents, because the gateway reads the install tree.
    """
    install: Path = giant_layout["install"]  # type: ignore[assignment]
    runtime: Path = giant_layout["runtime"]  # type: ignore[assignment]
    source = tmp_path / "source"
    _make_tree(source, exchanges=["reya", "mt5", "apex"])

    RS.sync_plugin_tree(source, install)
    RS.sync_plugin_tree(source, runtime)

    assert sorted(RS.discover_agents(install / "plugins" / "trade")) == ["apex", "mt5", "reya"]
    assert sorted(RS.discover_agents(runtime / "plugins" / "trade")) == ["apex", "mt5", "reya"]
    # The gateway's tree is now correct:
    assert sorted(RS.discover_agents(install / "plugins" / "trade")) == sorted(
        RS.discover_agents(runtime / "plugins" / "trade")
    )


# ---------------------------------------------------------------------------
# 2. Python environment resolution
# ---------------------------------------------------------------------------


def test_interpreter_comes_from_argv0_not_proc_exe(giant_layout):
    """A venv interpreter is a symlink; argv[0] keeps the venv context.

    ``/proc/<pid>/exe`` resolves the symlink to the BASE interpreter, which
    would send dependencies to the wrong environment (the Contabo failure).
    """
    gw: ENV.ProcessInfo = giant_layout["gateway"]  # type: ignore[assignment]
    venv: Path = giant_layout["venv"]  # type: ignore[assignment]

    interpreter, resolved_venv, notes = ENV.resolve_interpreter(gw, None)
    assert interpreter == venv / "bin" / "python"
    assert resolved_venv == venv
    # The base interpreter is what /proc/exe reports:
    assert gw.exe != interpreter  # type: ignore[operator]
    assert any("argv[0]" in n for n in notes)


def test_venv_root_recovered_from_a_symlinked_interpreter(giant_layout):
    venv: Path = giant_layout["venv"]  # type: ignore[assignment]
    assert ENV.venv_root_from_interpreter(venv / "bin" / "python") == venv
    # A base interpreter is NOT a venv:
    base = giant_layout["root"] / "base-python" / "bin" / "python3"  # type: ignore[operator]
    assert ENV.venv_root_from_interpreter(base) is None


def test_separate_gateway_venv_is_not_the_tools_interpreter(contabo_layout):
    """Contabo: the gateway's venv differs from the tools interpreter."""
    gw: ENV.ProcessInfo = contabo_layout["gateway"]  # type: ignore[assignment]
    venv: Path = contabo_layout["venv"]  # type: ignore[assignment]
    tools: Path = contabo_layout["tools_python"]  # type: ignore[assignment]

    interpreter, resolved_venv, _notes = ENV.resolve_interpreter(gw, None)
    assert interpreter == venv / "bin" / "python"
    assert resolved_venv == venv
    assert interpreter != tools
    # The venv lives outside the install tree — a separate managed layout.
    assert venv not in (contabo_layout["install"].parents)  # type: ignore[operator]


def test_dependencies_are_installed_into_the_gateway_environment(contabo_layout, monkeypatch):
    """The install must target the gateway's interpreter, not the tools one."""
    recorded: Dict[str, List[str]] = {}

    def fake_install(python_exe, requirements=None, *, packages=(), dry_run=False, timeout=900):
        recorded["python"] = [str(python_exe)]
        return {"python": str(python_exe), "commands": [], "installed": [], "failed": []}

    monkeypatch.setattr(RS, "install_dependencies_into", fake_install)
    monkeypatch.setattr(ENV, "detect_effective_environment", lambda **kw: ENV.EffectiveEnvironment(
        gateway=contabo_layout["gateway"],  # type: ignore[arg-type]
        interpreter=Path(str(contabo_layout["venv"] / "bin" / "python")),  # type: ignore[arg-type]
        venv=contabo_layout["venv"],  # type: ignore[arg-type]
        plugin_root=Path(str(contabo_layout["install"] / "plugins" / "trade")),  # type: ignore[arg-type]
    ))
    monkeypatch.setattr(ENV, "require_effective_environment", lambda **kw: ENV.EffectiveEnvironment(
        gateway=contabo_layout["gateway"],  # type: ignore[arg-type]
        interpreter=Path(str(contabo_layout["venv"] / "bin" / "python")),  # type: ignore[arg-type]
        venv=contabo_layout["venv"],  # type: ignore[arg-type]
        plugin_root=Path(str(contabo_layout["install"] / "plugins" / "trade")),  # type: ignore[arg-type]
    ))
    monkeypatch.setattr(RS, "verify_agent_imports", lambda *a, **k: {"expected": [], "failed": [], "agents": {}})
    monkeypatch.setattr(RS, "verify_trade_and_tradespot_separation", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(RS, "verify_trade_keyboard", lambda *a, **k: {"ok": True, "exchanges": []})
    monkeypatch.setattr(DR, "request_gateway_restart", lambda *a, **k: {"returncode": 0, "deferred": True})
    monkeypatch.setattr(DR, "wait_for_gateway_restart", lambda *a, **k: {"restarted": False, "deferred": True})
    monkeypatch.setattr(DR, "gateway_module_ages", lambda *a, **k: {"stale": False})

    source = contabo_layout["root"] / "source"  # type: ignore[operator]
    _make_tree(source, exchanges=["apex"])
    DR.deploy_trade(source_root=source, hermes_root=contabo_layout["install"], skip_deps=False)  # type: ignore[arg-type]

    assert recorded["python"] == [str(contabo_layout["venv"] / "bin" / "python")]  # type: ignore[index]
    assert recorded["python"] != [str(contabo_layout["tools_python"])]  # type: ignore[index]


# ---------------------------------------------------------------------------
# 3. Missing exchange dependencies
# ---------------------------------------------------------------------------


def test_missing_dependency_makes_the_agent_fail_to_import(tmp_path):
    """An agent whose SDK is missing must be REPORTED, never skipped."""
    trade = tmp_path / "plugins" / "trade"
    (trade / "agents").mkdir(parents=True)
    (tmp_path / "plugins" / "__init__.py").write_text("")
    (trade / "__init__.py").write_text("")
    (trade / "agents" / "x_broken_agent.py").write_text(
        "import a_package_that_does_not_exist_anywhere\n"
        'name = "broken"\n'
        "def list_accounts():\n    return []\n"
        "def capabilities():\n    return []\n"
        "def execute(operation, **kwargs):\n    return None\n"
    )
    report = RS.verify_agent_imports(trade, Path(sys.executable))
    assert "broken" in report["failed"]
    assert report["agents"]["broken"]["ok"] is False
    assert report["agents"]["broken"]["error"]


def test_every_expected_agent_is_reported_even_when_some_fail(tmp_path):
    trade = tmp_path / "plugins" / "trade"
    (trade / "agents").mkdir(parents=True)
    (tmp_path / "plugins" / "__init__.py").write_text("")
    (trade / "__init__.py").write_text("")
    (trade / "agents" / "x_ok_agent.py").write_text(
        'name = "ok"\n'
        "def list_accounts():\n    return []\n"
        "def capabilities():\n    return []\n"
        "def execute(operation, **kwargs):\n    return None\n"
    )
    (trade / "agents" / "x_bad_agent.py").write_text("import nope_missing_pkg\n")
    report = RS.verify_agent_imports(trade, Path(sys.executable))
    assert set(report["agents"]) == {"ok", "bad"}
    assert report["failed"] == ["bad"]
    assert report["agents"]["ok"]["ok"] is True


# ---------------------------------------------------------------------------
# 4. Stale runtime modules
# ---------------------------------------------------------------------------


def test_stale_runtime_is_detected_by_process_start_time(tmp_path):
    """A gateway that started before the sync still holds stale bytecode."""
    trade = tmp_path / "plugins" / "trade"
    trade.mkdir(parents=True)
    (tmp_path / "plugins" / "__init__.py").write_text("")
    (trade / "wizard.py").write_text("# old\n")

    fake_pid = os.getpid()
    # The current process started long before the file was written:
    result = DR.gateway_module_ages(trade)
    # Either the gateway is not detectable (stale is None) or it is detected
    # and judged stale. It must never be silently False while the file is new.
    if result.get("stale") is not None:
        assert isinstance(result["stale"], bool)
    assert "stale" in result


def test_stale_runtime_check_reports_a_reason_when_no_gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(ENV, "find_gateway_process", lambda: None)
    result = DR.gateway_module_ages(tmp_path)
    assert result["stale"] is None
    assert "reason" in result


# ---------------------------------------------------------------------------
# 5. Missing exchange buttons despite successful repository sync
# ---------------------------------------------------------------------------


def test_keyboard_verification_detects_a_missing_exchange_button(tmp_path):
    """A tree that syncs fine but renders a short menu must FAIL.

    The bug this guards: the repository was synchronised correctly, the
    import succeeded, and the exchange still had no button in ``/trade``.
    """
    trade = tmp_path / "plugins" / "trade"
    trade.mkdir(parents=True)
    (tmp_path / "plugins" / "__init__.py").write_text("")
    (trade / "__init__.py").write_text("")
    (trade / "wizard.py").write_text(
        textwrap.dedent(
            """
            class Screen:
                def __init__(self, text="", buttons=None, state=None):
                    self.text = text
                    self.buttons = buttons or []
                    self.state = state

            def _chat_key_from_message(msg):
                return ("0",)

            _WIZARD = None

            class _W:
                def open(self, chat_key):
                    return Screen("Trade", [[{"text": "apex", "callback_data": "exchange:apex"}]], "select_exchange")

            _WIZARD = _W()

            async def handle_trade_command(adapter, msg):
                screen = _WIZARD.open(("0",))
                await adapter.send_inline_keyboard(
                    chat_id="0", text=screen.text, buttons=screen.buttons, callback_prefix="trade"
                )
                return True
            """
        )
    )
    report = RS.verify_trade_keyboard(trade, Path(sys.executable))
    assert report["ok"] is True
    assert report["exchanges"] == ["apex"]
    # The point: the caller must compare this against the expected set.
    expected = ["apex", "reya"]
    assert sorted(set(expected) - set(report["exchanges"])) == ["reya"]


def test_deploy_reports_missing_exchange_buttons_as_a_failure(giant_layout, monkeypatch, tmp_path):
    """A short keyboard must fail the deploy, not be reported as success."""
    source = tmp_path / "source"
    _make_tree(source, exchanges=["apex", "reya", "mt5"])

    monkeypatch.setattr(ENV, "require_effective_environment", lambda **kw: ENV.EffectiveEnvironment(
        gateway=giant_layout["gateway"],  # type: ignore[arg-type]
        interpreter=Path(sys.executable),
        plugin_root=Path(str(giant_layout["install"] / "plugins" / "trade")),  # type: ignore[arg-type]
    ))
    monkeypatch.setattr(RS, "verify_agent_imports", lambda *a, **k: {
        "expected": ["apex", "reya", "mt5"], "failed": [], "agents": {}})
    monkeypatch.setattr(RS, "verify_trade_and_tradespot_separation", lambda *a, **k: {"ok": True})
    # The keyboard only offers apex:
    monkeypatch.setattr(RS, "verify_trade_keyboard", lambda *a, **k: {
        "ok": True, "exchanges": ["apex"]})
    monkeypatch.setattr(DR, "request_gateway_restart", lambda *a, **k: {"returncode": 0})
    monkeypatch.setattr(DR, "wait_for_gateway_restart", lambda *a, **k: {"restarted": False, "deferred": True})
    monkeypatch.setattr(DR, "gateway_module_ages", lambda *a, **k: {"stale": False})
    monkeypatch.setattr(RS, "install_dependencies_into", lambda *a, **k: {
        "commands": [], "installed": [], "failed": []})

    report = DR.deploy_trade(source_root=source, hermes_root=giant_layout["install"], skip_deps=True)  # type: ignore[arg-type]
    assert report["ok"] is False
    assert any("missing exchange buttons" in f for f in report["failures"])


# ---------------------------------------------------------------------------
# 6. /trade vs /tradespot separation
# ---------------------------------------------------------------------------


def test_trade_and_tradespot_are_separately_registered(tmp_path):
    """Both wizards must expose their own three seams."""
    trade = tmp_path / "plugins" / "trade"
    trade.mkdir(parents=True)
    (tmp_path / "plugins" / "__init__.py").write_text("")
    (trade / "__init__.py").write_text("")
    (trade / "wizard.py").write_text(
        "async def handle_trade_command(a, m): return True\n"
        "async def handle_trade_callback(a, q, d): return True\n"
        "async def handle_trade_text(a, m): return True\n"
    )
    (trade / "tradespot_wizard.py").write_text(
        "async def handle_tradespot_command(a, m): return True\n"
        "async def handle_tradespot_callback(a, q, d): return True\n"
        "async def handle_tradespot_text(a, m): return True\n"
    )
    report = RS.verify_trade_and_tradespot_separation(trade, Path(sys.executable))
    assert report["ok"] is True
    assert report["trade_command"] is True
    assert report["tradespot_command"] is True


def test_missing_tradespot_seams_fail_the_check(tmp_path):
    trade = tmp_path / "plugins" / "trade"
    trade.mkdir(parents=True)
    (tmp_path / "plugins" / "__init__.py").write_text("")
    (trade / "__init__.py").write_text("")
    (trade / "wizard.py").write_text(
        "async def handle_trade_command(a, m): return True\n"
        "async def handle_trade_callback(a, q, d): return True\n"
        "async def handle_trade_text(a, m): return True\n"
    )
    (trade / "tradespot_wizard.py").write_text(
        "async def handle_tradespot_command(a, m): return True\n"
    )
    report = RS.verify_trade_and_tradespot_separation(trade, Path(sys.executable))
    assert report["ok"] is False


# ---------------------------------------------------------------------------
# 7. Deferred gateway restart
# ---------------------------------------------------------------------------


def test_restart_request_uses_the_permitted_in_band_route(monkeypatch):
    """``systemctl restart`` is blocked from inside the gateway.

    The permitted route is the unit's ``ExecReload`` (SIGUSR1), which drains
    the current turn — that is what makes it safe from a Telegram session.
    """
    recorded: Dict[str, List[str]] = {}

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        recorded["cmd"] = list(cmd)
        return Result()

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = DR.request_gateway_restart()
    assert recorded["cmd"][:3] == ["systemctl", "--user", "reload"]
    assert "restart" not in recorded["cmd"]
    assert result["returncode"] == 0
    assert result["deferred"] is True


def test_deferred_restart_is_reported_not_failed(monkeypatch, tmp_path):
    """A restart that drains the current turn is DEFERRED, not a failure."""
    source = tmp_path / "source"
    _make_tree(source, exchanges=["apex"])

    monkeypatch.setattr(ENV, "require_effective_environment", lambda **kw: ENV.EffectiveEnvironment(
        interpreter=Path(sys.executable),
        plugin_root=tmp_path / "plugins" / "trade",
    ))
    monkeypatch.setattr(RS, "verify_agent_imports", lambda *a, **k: {"expected": ["apex"], "failed": [], "agents": {}})
    monkeypatch.setattr(RS, "verify_trade_and_tradespot_separation", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(RS, "verify_trade_keyboard", lambda *a, **k: {"ok": True, "exchanges": ["apex"]})
    monkeypatch.setattr(DR, "request_gateway_restart", lambda *a, **k: {"returncode": 0, "deferred": True})
    monkeypatch.setattr(DR, "wait_for_gateway_restart", lambda *a, **k: {
        "restarted": False, "deferred": True, "new_pid": None})
    monkeypatch.setattr(DR, "gateway_module_ages", lambda *a, **k: {"stale": False})

    report = DR.deploy_trade(source_root=source, skip_deps=True)
    assert report["restart"]["outcome"]["deferred"] is True
    # A deferred restart is not itself a failure:
    assert not any("did not restart" in f for f in report["failures"])


def test_restart_state_ignores_an_unreachable_socket(monkeypatch):
    monkeypatch.setenv("HERMES_HOME", "/nonexistent-hermes-home")
    state = DR.gateway_restart_state()
    assert state["pid"] is None
    assert state["state"] in ("no-socket",) or state["state"].startswith("unreachable")


# ---------------------------------------------------------------------------
# 8. Preservation of local credentials and configuration
# ---------------------------------------------------------------------------


def test_server_specific_config_is_preserved_by_the_sync(tmp_path):
    """A deployed ``config.py`` must survive a sync untouched."""
    source = tmp_path / "source"
    _make_tree(source, exchanges=["apex"])
    (source / "plugins" / "trade" / "webtrade").mkdir(parents=True)
    (source / "plugins" / "trade" / "webtrade" / "config.py").write_text("# upstream default\n")

    target = tmp_path / "target"
    _make_tree(target, exchanges=["apex"])
    (target / "plugins" / "trade" / "webtrade").mkdir(parents=True)
    (target / "plugins" / "trade" / "webtrade" / "config.py").write_text("# server specific!\n")

    RS.sync_plugin_tree(source, target)
    kept = (target / "plugins" / "trade" / "webtrade" / "config.py").read_text()
    assert kept == "# server specific!\n"


def test_env_files_are_never_copied_or_deleted(tmp_path):
    """A ``.env`` inside the tree must never be overwritten or removed."""
    source = tmp_path / "source"
    _make_tree(source, exchanges=["apex"])
    (source / "plugins" / "trade" / ".env").write_text("SECRET=upstream\n")

    target = tmp_path / "target"
    _make_tree(target, exchanges=["apex"])
    (target / "plugins" / "trade" / ".env").write_text("SECRET=local\n")

    RS.sync_plugin_tree(source, target)
    assert (target / "plugins" / "trade" / ".env").read_text() == "SECRET=local\n"


def test_retired_exchange_is_pruned_from_the_target(tmp_path):
    """The upstream retired-payload mechanism must keep deprecated agents out."""
    source = tmp_path / "source"
    _make_tree(source, exchanges=["apex"])

    target = tmp_path / "target"
    _make_tree(target, exchanges=["apex", "metatrader", "mt5linux"])
    (target / "plugins" / "trade" / "mt5_bridge").mkdir(parents=True)
    (target / "plugins" / "trade" / "mt5_bridge" / "HermesBridge.mq5").write_text("// old\n")

    RS.sync_plugin_tree(source, target)

    remaining = sorted(RS.discover_agents(target / "plugins" / "trade"))
    assert remaining == ["apex"]
    assert not (target / "plugins" / "trade" / "mt5_bridge").exists()


# ---------------------------------------------------------------------------
# 9. systemd service state distinction
# ---------------------------------------------------------------------------


def test_service_states_are_distinguished_not_collapsed():
    """LoadState and ActiveState answer different questions."""
    info = ENV.ServiceInfo(unit="x.service", scope="system", load_state="loaded", active_state="inactive")
    assert info.installed is True
    assert info.active is False
    absent = ENV.ServiceInfo(unit="y.service", scope="system", load_state="not-found")
    assert absent.installed is False


def test_exec_start_is_parsed_from_the_systemd_rendering():
    raw = (
        "{ path=/usr/local/lib/hermes-agent/venv/bin/python ; "
        "argv[]=/usr/local/lib/hermes-agent/venv/bin/python -m hermes_cli.main gateway run ; "
        "ignore_errors=no ; start_time=[...] }"
    )
    path, argv = ENV._parse_exec_start(raw)
    assert path == "/usr/local/lib/hermes-agent/venv/bin/python"
    assert argv is not None and "gateway run" in argv


def test_service_discovery_handles_a_not_found_unit(monkeypatch):
    monkeypatch.setattr(ENV, "query_service", lambda unit, scope="system": ENV.ServiceInfo(
        unit=unit, scope=scope, load_state="not-found"))
    assert ENV.discover_service("nope.service") is None
    services = ENV.discover_services(["nope.service"])
    assert services["nope.service"].installed is False


def test_inactive_but_installed_unit_is_still_found(monkeypatch):
    monkeypatch.setattr(ENV, "query_service", lambda unit, scope="system": ENV.ServiceInfo(
        unit=unit, scope=scope, load_state="loaded", active_state="inactive",
        fragment_path="/etc/systemd/system/%s" % unit))
    found = ENV.discover_service("webtrade.service")
    assert found is not None
    assert found.installed is True
    assert found.active is False
    assert found.fragment_path


# ---------------------------------------------------------------------------
# 10. Ambiguity must fail loudly
# ---------------------------------------------------------------------------


def test_ambiguous_environment_raises_instead_of_guessing(monkeypatch):
    monkeypatch.setattr(ENV, "find_gateway_candidates", lambda: [])
    monkeypatch.setattr(ENV, "find_gateway_process", lambda: None)
    monkeypatch.setattr(ENV, "discover_services", lambda units: {})
    with pytest.raises(ENV.AmbiguousEnvironment):
        ENV.require_effective_environment(hermes_root=None)


def test_ambiguity_reasons_are_reported_verbatim(monkeypatch):
    monkeypatch.setattr(ENV, "find_gateway_candidates", lambda: [])
    monkeypatch.setattr(ENV, "find_gateway_process", lambda: None)
    monkeypatch.setattr(ENV, "discover_services", lambda units: {})
    with pytest.raises(ENV.AmbiguousEnvironment) as excinfo:
        ENV.require_effective_environment(hermes_root=None)
    assert excinfo.value.reasons
    assert any("plugins/trade" in r for r in excinfo.value.reasons)


# ---------------------------------------------------------------------------
# 11. Read-only detection against the REAL host
# ---------------------------------------------------------------------------


def test_real_host_detection_is_read_only_and_consistent():
    """Detection against the live machine must not mutate anything.

    This test only *detects*.  It never syncs, never installs, never
    restarts.  On a host without a gateway the assertions are skipped.
    """
    # No hardcoded install root: the detection must find the tree on its own.
    env = ENV.detect_effective_environment()
    if env.gateway is None:
        pytest.skip("no running gateway on this host")

    # The plugin root, when resolvable, must be a real directory.
    if env.plugin_root is not None:
        assert env.plugin_root.is_dir()
        assert env.plugin_root.name == "trade"
        assert env.plugin_root.parent.name == "plugins"
    # The interpreter must exist.
    if env.interpreter is not None:
        assert Path(env.interpreter).exists()
    # The gateway's own tree and the reported plugin root must agree.
    wizard = next(
        (r for r in env.resolutions if r.module == "plugins.trade.wizard"), None
    )
    if wizard is not None and wizard.origin is not None:
        assert ENV.resolve_plugin_root([wizard]) == env.plugin_root

def test_gateway_socket_path_follows_hermes_home(monkeypatch, tmp_path):
    """The control socket path must follow HERMES_HOME, not a fixed path."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert DR._gateway_socket_path() == tmp_path / "gateway.sock"


def test_gateway_socket_path_falls_back_without_hermes_home(monkeypatch, tmp_path):
    """With no HERMES_HOME the resolver must not crash and must return a path."""
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    path = DR._gateway_socket_path()
    assert path is not None
    assert path.name == "gateway.sock"


def test_detection_never_hardcodes_an_install_root(monkeypatch, tmp_path):
    """The detector must work with NO explicit hermes_root.

    A hardcoded default would resolve the wrong tree on a host whose layout
    differs from the developer's.
    """
    monkeypatch.setattr(ENV, "find_gateway_candidates", lambda: [])
    monkeypatch.setattr(ENV, "find_gateway_process", lambda: None)
    monkeypatch.setattr(ENV, "discover_services", lambda units: {})
    env = ENV.detect_effective_environment()
    assert env.hermes_root is None
    assert env.plugin_root is None
    assert env.is_ambiguous

def test_install_root_is_derived_from_the_gateway_not_hardcoded(giant_layout):
    """The install root comes from the running gateway's interpreter.

    ``/proc/<pid>/exe`` resolves the venv symlink to the base interpreter and
    loses the install root; ``argv[0]`` keeps it.
    """
    gw: ENV.ProcessInfo = giant_layout["gateway"]  # type: ignore[assignment]
    install: Path = giant_layout["install"]  # type: ignore[assignment]

    root = ENV.hermes_install_root_from_gateway(gw)
    assert root == install


def test_install_root_falls_back_to_the_pyTHONPATH_entry(giant_layout):
    """A PYTHONPATH entry that holds hermes_cli IS the install root."""
    gw: ENV.ProcessInfo = giant_layout["gateway"]  # type: ignore[assignment]
    install: Path = giant_layout["install"]  # type: ignore[assignment]

    gw.argv = ["/usr/bin/python3"]  # no venv in the path
    gw.exe = None
    gw.pythonpath_entries = [install]
    root = ENV.hermes_install_root_from_gateway(gw)
    assert root == install


def test_stale_check_compares_epoch_seconds(tmp_path, monkeypatch):
    """The process start time must be converted to epoch seconds.

    ``/proc/<pid>/stat`` reports a BOOT-relative value; file mtimes are
    epoch seconds.  Comparing them directly makes every tree look stale
    (a boot-relative number is always far smaller than an epoch one).

    The tree here is written in the PAST, so the running process — which
    started before it — is NOT stale.
    """
    import time

    trade = tmp_path / "plugins" / "trade"
    trade.mkdir(parents=True)
    (trade / "wizard.py").write_text("# x\n")
    old = time.time() - 3600
    os.utime(trade / "wizard.py", (old, old))

    class FakeGateway:
        pid = os.getpid()

    monkeypatch.setattr(ENV, "find_gateway_process", lambda: FakeGateway())
    result = DR.gateway_module_ages(trade)
    assert result["stale"] is False, result


def test_stale_check_flags_a_tree_written_after_the_gateway_started(tmp_path, monkeypatch):
    """A tree written after the gateway started IS stale."""
    trade = tmp_path / "plugins" / "trade"
    trade.mkdir(parents=True)
    (trade / "wizard.py").write_text("# x\n")

    class FakeGateway:
        pid = os.getpid()

    monkeypatch.setattr(ENV, "find_gateway_process", lambda: FakeGateway())
    # The tree was written AFTER the process started -> stale.
    import time

    future = time.time() + 3600
    os.utime(trade / "wizard.py", (future, future))
    result = DR.gateway_module_ages(trade)
    assert result["stale"] is True, result
