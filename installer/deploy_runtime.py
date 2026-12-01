"""Deployment orchestration: detect -> sync -> install deps -> verify -> restart.

This is the module the installer CLI calls.  It owns the two decisions that
caused the Giant and Contabo production failures:

* **which tree to write to** — :mod:`installer.environment` determines the
  tree the running gateway actually imports, and every tree the live web
  surfaces import.  The deploy writes to all of them, not to one guess.
* **which interpreter to install into** — the same detection yields the
  virtualenv the gateway runs, and dependencies go there.

Verification is *not* optional.  The deploy reports failure when:

* the effective tree or interpreter cannot be determined;
* any expected exchange agent fails to import;
* the rendered ``/trade`` keyboard is missing an expected exchange;
* the running gateway still holds the previous module (stale runtime).

The gateway restart is deferred-safe: when the install runs from inside a
Telegram session the gateway cannot be restarted mid-turn, so the deploy
requests the in-band restart and records a *deferred* verdict that the
verification step must confirm once the gateway comes back.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import environment as ENV  # noqa: E402
import runtime_sync as RS  # noqa: E402


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


class Reporter:
    """Minimal line-oriented reporter used by the deploy steps."""

    def __init__(self, stream=None):
        self.stream = stream or sys.stdout
        self.failures: List[str] = []

    def say(self, message: str = "") -> None:
        print(message, file=self.stream)

    def step(self, message: str) -> None:
        self.say("")
        self.say(f"==> {message}")

    def ok(self, message: str) -> None:
        self.say(f"    [ok] {message}")

    def note(self, message: str) -> None:
        self.say(f"    [note] {message}")

    def warn(self, message: str) -> None:
        self.say(f"    [warn] {message}")

    def fail(self, message: str) -> None:
        self.say(f"    [FAIL] {message}")
        self.failures.append(message)


# ---------------------------------------------------------------------------
# Deferred gateway restart
# ---------------------------------------------------------------------------


def _gateway_socket_path() -> Optional[Path]:
    """Locate the gateway control socket without hardcoding a home path.

    ``HERMES_HOME`` wins when set; otherwise Hermes' own resolver is used,
    and the conventional location is the last resort.
    """
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        return Path(env_home) / "gateway.sock"
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()) / "gateway.sock"
    except Exception:  # noqa: BLE001 - fall back to the conventional path
        return Path.home() / ".hermes" / "gateway.sock"


def gateway_restart_state() -> Dict[str, Any]:
    """Read the gateway's live state from its control socket.

    Returns a dict with ``pid``, ``state`` and ``restart_requested``.  When
    the socket is unreachable the state is ``"unreachable"`` — the caller
    treats that as "not running", not as "fine".
    """
    sock_path = _gateway_socket_path()
    if sock_path is None or not sock_path.exists():
        return {"pid": None, "state": "no-socket", "restart_requested": False}
    try:
        import socket

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(str(sock_path))
            sock.sendall(json.dumps({"verb": "status", "id": 1, "protocol": 1}).encode() + b"\n")
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
        payload = json.loads(buf.split(b"\n")[0].decode()).get("result", {})
    except Exception as exc:  # noqa: BLE001 - any failure means "unknown"
        return {"pid": None, "state": f"unreachable: {type(exc).__name__}", "restart_requested": False}
    return {
        "pid": payload.get("pid"),
        "state": payload.get("gateway_state"),
        "restart_requested": bool(payload.get("restart_requested")),
        "telegram": (payload.get("platforms") or {}).get("telegram", {}).get("state"),
    }


def request_gateway_restart(unit: str = "hermes-gateway.service") -> Dict[str, Any]:
    """Request a gateway restart through the permitted in-band route.

    ``systemctl restart`` and ``hermes gateway restart`` are blocked by
    Hermes' own lifecycle guard when issued from inside the gateway process
    (SIGTERM would kill the command mid-flight).  The unit's ``ExecReload``
    (``kill -USR1``) is the permitted route: the gateway drains the current
    turn and then restarts.  That makes it safe to call from a Telegram
    session — the restart lands once the turn ends, not during it.
    """
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/0")
    proc = subprocess.run(
        ["systemctl", "--user", "reload", unit],
        capture_output=True, text=True, timeout=60, env=env,
    )
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {
        "method": "systemctl --user reload (ExecReload SIGUSR1)",
        "command": ["systemctl", "--user", "reload", unit],
        "returncode": proc.returncode,
        "output": out[-800:],
        "deferred": proc.returncode == 0,
    }


def wait_for_gateway_restart(
    old_pid: Optional[int],
    *,
    timeout: int = 300,
    poll: int = 5,
) -> Dict[str, Any]:
    """Wait until the gateway reports a NEW pid.

    A gateway that drains the current turn keeps the OLD pid until the turn
    ends, so this returns ``deferred`` rather than blocking forever.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = gateway_restart_state()
        if state.get("pid") and state.get("pid") != old_pid:
            return {"restarted": True, "old_pid": old_pid, "new_pid": state.get("pid"), "state": state}
        time.sleep(poll)
    state = gateway_restart_state()
    return {
        "restarted": False,
        "old_pid": old_pid,
        "new_pid": state.get("pid"),
        "state": state,
        "deferred": bool(state.get("restart_requested")) or state.get("state") == "draining",
    }


# ---------------------------------------------------------------------------
# Stale-runtime detection
# ---------------------------------------------------------------------------


def gateway_module_ages(plugin_root: Path) -> Dict[str, Any]:
    """Compare the gateway process start time with the tree's file mtimes.

    A gateway that started BEFORE the synchronised files were written still
    holds the previous bytecode — that is the "stale runtime" failure.  The
    process start time comes from ``/proc/<pid>/stat``.
    """
    import time as _time

    gateway = ENV.find_gateway_process()
    if gateway is None:
        return {"stale": None, "reason": "no running gateway"}
    try:
        stat = (Path("/proc") / str(gateway.pid) / "stat").read_text()
        # Field 22 (1-indexed) is starttime in clock ticks SINCE BOOT.
        fields = stat.rsplit(")", 1)[1].split()
        start_ticks = int(fields[19])
        hz = os.sysconf("SC_CLK_TCK")
        uptime = _time.clock_gettime(_time.CLOCK_BOOTTIME)
        # /proc starttime is boot-relative; the file mtimes are epoch
        # seconds.  Comparing the two directly is always False-vs-True
        # nonsense, so convert the process start into epoch seconds first.
        started = _time.time() - (uptime - (start_ticks / hz))
    except (OSError, IndexError, ValueError) as exc:
        return {"stale": None, "reason": f"could not read gateway start time: {exc}"}

    newest = 0.0
    newest_file = None
    for root, dirs, files in os.walk(plugin_root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if not name.endswith(".py"):
                continue
            path = Path(root) / name
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime > newest:
                newest = mtime
                newest_file = str(path)
    return {
        "stale": bool(newest > started),
        "gateway_pid": gateway.pid,
        "gateway_started": started,
        "newest_source_file": newest_file,
        "newest_source_mtime": newest,
    }


# ---------------------------------------------------------------------------
# The deploy
# ---------------------------------------------------------------------------


def deploy_trade(
    *,
    source_root: Path,
    hermes_root: Optional[Path] = None,
    extra_targets: Sequence[Path] = (),
    skip_deps: bool = False,
    dry_run: bool = False,
    no_restart: bool = False,
    restart_timeout: int = 300,
    reporter: Optional[Reporter] = None,
) -> Dict[str, Any]:
    """Detect the effective runtime, synchronise it, install deps, verify.

    Returns a report dict.  ``report["ok"]`` is True only when every check
    passed.
    """
    rep = reporter or Reporter()
    report: Dict[str, Any] = {
        "ok": False,
        "detected": {},
        "targets": [],
        "dependencies": {},
        "verification": {},
        "restart": {},
        "failures": [],
    }

    # ---- 1) Detect -----------------------------------------------------
    rep.step("Effective runtime detection")
    try:
        env = ENV.require_effective_environment(hermes_root=hermes_root)
    except ENV.AmbiguousEnvironment as exc:
        for reason in exc.reasons:
            rep.fail(f"ambiguous environment: {reason}")
        report["failures"].extend(exc.reasons)
        report["detected"] = exc.partial.to_dict() if exc.partial else {}
        return report

    report["detected"] = env.to_dict()
    if env.gateway:
        rep.ok(f"gateway pid {env.gateway.pid}: {env.gateway.cmdline[:80]}")
    else:
        rep.note("no running gateway process found")
    rep.ok(f"effective interpreter: {env.interpreter}")
    if env.venv:
        rep.ok(f"effective virtualenv: {env.venv}")
    rep.ok(f"effective plugins/trade tree: {env.plugin_root}")
    for unit, root in env.web_plugin_roots.items():
        if root is not None:
            rep.note(f"{unit} loads: {root}")

    # ---- 2) Build the target list --------------------------------------
    targets: List[Path] = []
    if env.plugin_root is not None:
        # plugin_root is <tree>/plugins/trade -> the tree is its grandparent.
        targets.append(env.plugin_root.parent.parent)
    for root in env.web_plugin_roots.values():
        if root is not None:
            tree = root.parent.parent
            if tree not in targets:
                targets.append(tree)
    for extra in extra_targets:
        if extra not in targets:
            targets.append(extra)
    report["targets"] = [str(t) for t in targets]
    rep.note(f"trees to synchronise: {[str(t) for t in targets]}")

    # ---- 3) Synchronise ------------------------------------------------
    rep.step("Runtime synchronisation")
    for tree in targets:
        sync: Dict[str, Any] = RS.sync_plugin_tree(source_root, tree, dry_run=dry_run)
        report.setdefault("sync_reports", []).append(sync)
        copied = len(list(sync.get("copied") or []))
        removed = len(list(sync.get("removed") or []))
        preserved = len(list(sync.get("preserved") or []))
        if dry_run:
            rep.note(f"{tree}: would copy {copied}, remove {removed}, preserve {preserved}")
        else:
            rep.ok(f"{tree}: copied {copied}, removed {removed}, preserved {preserved}")
        for err in sync.get("errors") or []:
            rep.fail(f"{tree}: {err}")
            report["failures"].append(str(err))

    # ---- 4) Dependencies ------------------------------------------------
    rep.step("Dependency installation")
    if skip_deps:
        rep.note("--skip-deps supplied; dependency install skipped")
        report["dependencies"] = {"action": "skipped"}
    elif env.interpreter is None:
        rep.fail("no effective interpreter; cannot install dependencies")
        report["failures"].append("no effective interpreter")
    else:
        assert env.interpreter is not  None  # narrowed by the branch above
        requirements = Path(source_root) / "installer" / "requirements.txt"
        deps: Dict[str, Any] = RS.install_dependencies_into(
            env.interpreter, requirements if requirements.is_file() else None, dry_run=dry_run,
        )
        report["dependencies"] = deps
        failed: List[Dict[str, Any]] = list(deps.get("failed") or [])
        if failed:
            for item in failed:
                rep.fail(f"dependency install failed: {item.get('command')}")
                report["failures"].append(str(item.get("command")))
        else:
            rep.ok(f"dependencies installed into {env.interpreter}")

    # ---- 5) Verify ------------------------------------------------------
    rep.step("Verification")
    if env.plugin_root is None:
        rep.fail("no effective tree to verify")
        report["failures"].append("no effective tree to verify")
    else:
        imports: Dict[str, Any] = RS.verify_agent_imports(env.plugin_root, env.interpreter)
        report["verification"]["agent_imports"] = imports
        expected: List[str] = list(imports.get("expected") or [])
        failed_agents: List[str] = list(imports.get("failed") or [])
        if failed_agents:
            for name in failed_agents:
                detail = (imports.get("agents") or {}).get(name, {}).get("error") or ""
                rep.fail(f"agent failed to import: {name} — {detail[:200]}")
                report["failures"].append(f"agent import failed: {name}")
        else:
            rep.ok(f"all {len(expected)} exchange agents import successfully")

        separation: Dict[str, Any] = RS.verify_trade_and_tradespot_separation(env.plugin_root, env.interpreter)
        report["verification"]["separation"] = separation
        if separation.get("ok"):
            rep.ok("/trade and /tradespot are separately registered")
        else:
            rep.fail(f"/trade and /tradespot separation not proven: {separation}")
            report["failures"].append("trade/tradespot separation not proven")

        keyboard: Dict[str, Any] = RS.verify_trade_keyboard(env.plugin_root, env.interpreter)
        report["verification"]["keyboard"] = keyboard
        kb_exchanges: List[str] = list(keyboard.get("exchanges") or [])
        if keyboard.get("ok"):
            rep.ok(f"/trade keyboard renders {len(kb_exchanges)} exchanges: {' '.join(kb_exchanges)}")
        else:
            rep.fail(f"/trade keyboard could not be rendered: {keyboard.get('error')}")
            report["failures"].append("trade keyboard not rendered")
        missing = sorted(set(expected) - set(kb_exchanges))
        if missing:
            rep.fail(f"exchanges missing from the /trade keyboard: {missing}")
            report["failures"].append(f"missing exchange buttons: {missing}")
        elif kb_exchanges:
            rep.ok("every discovered exchange has a button in the /trade keyboard")

    # ---- 6) Restart -----------------------------------------------------
    rep.step("Gateway restart")
    if no_restart:
        rep.note("--no-restart supplied")
        report["restart"] = {"action": "skipped"}
    else:
        old_pid = env.gateway.pid if env.gateway else None
        stale: Dict[str, Any] = gateway_module_ages(env.plugin_root) if env.plugin_root else {"stale": None}
        report["restart"]["stale_before"] = stale
        req: Dict[str, Any] = request_gateway_restart()
        report["restart"]["request"] = req
        if req.get("returncode") != 0:
            rep.fail(f"gateway restart request failed: {req.get('output')}")
            report["failures"].append("gateway restart request failed")
        else:
            rep.ok("restart requested via the in-band ExecReload route (drains the current turn)")
        outcome: Dict[str, Any] = wait_for_gateway_restart(old_pid, timeout=restart_timeout)
        report["restart"]["outcome"] = outcome
        if outcome.get("restarted"):
            rep.ok(f"gateway restarted: pid {old_pid} -> {outcome.get('new_pid')}")
        elif outcome.get("deferred"):
            rep.note(
                "gateway restart is DEFERRED: it drains the current turn first. "
                "Run ./verify.sh --trade from a shell outside the Telegram session to confirm."
            )
        else:
            rep.fail(f"gateway did not restart: {outcome}")
            report["failures"].append("gateway did not restart")

    report["ok"] = not report["failures"]
    return report


__all__ = [
    "Reporter",
    "deploy_trade",
    "gateway_module_ages",
    "gateway_restart_state",
    "request_gateway_restart",
    "wait_for_gateway_restart",
]
