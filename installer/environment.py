"""Effective-runtime detection for the KAM installer.

Why this module exists
----------------------
Two real deployments failed in ways that a file-copy installer cannot see:

**Giant — import-path shadowing.**  The KAM tree was synchronised into a
runtime directory that the gateway never imports.  Hermes' gateway entry
points (``hermes_cli/main.py`` and ``gateway/run.py``) both do
``sys.path.insert(0, <hermes install root>)``, so ``plugins.trade`` resolves
against the INSTALL TREE even when ``PYTHONPATH`` points at a different
runtime directory.  A ``TradeDesk.list_exchanges()`` probe run in a plain
interpreter therefore proves nothing: it can import the *wrong* tree and
report a healthy exchange list while the running gateway still holds stale
agents.

**Contabo — Python environment mismatch.**  Dependencies were installed into
the *tools* interpreter (a shell ``python3``) instead of the virtualenv the
gateway actually runs.  Every agent with a third-party SDK import then fails
to import, and ``TradeDesk`` silently skips it — the ``/trade`` menu comes
up short with no error anywhere.

Both failures share one root cause: the installer assumed which tree and
which interpreter were live, instead of asking the running system.

Design rules
------------
* **Never infer the environment from ``/proc/<pid>/exe`` alone.**  A virtualenv's
  ``bin/python`` is a *symlink* to the base interpreter, so ``/proc/<pid>/exe``
  reports the base interpreter and loses the virtualenv context.  The
  virtualenv is recovered from the process's ``argv[0]`` (the path as
  invoked) and cross-checked against the service unit's ``ExecStart``.
* **Distinguish the systemd service states.**  ``LoadState``,
  ``ActiveState``, ``MainPID``, ``ExecStart``, ``WorkingDirectory`` and
  ``FragmentPath`` answer different questions: a unit can be *installed but
  inactive* (a real deployment target) or *not found* (absent).  Both system
  and user scopes are consulted.
* **Fail explicitly.**  When the effective tree or interpreter cannot be
  determined, :func:`require_effective_environment` raises
  :class:`AmbiguousEnvironment` with the reasons, instead of letting the
  caller deploy into an assumed location.

Nothing in here mutates the system and nothing in here touches credentials.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Module names whose *effective* location identifies the live plugin tree.
PLUGIN_MODULE_PROBES: Tuple[str, ...] = (
    "plugins.trade.wizard",
    "plugins.trade.tradedesk",
    "plugins.trade.agents",
)

#: The module prefix that identifies an exchange agent tree.
AGENT_MODULE_PREFIX = "plugins.trade.agents.x_"

#: Services whose runtime trees carry the trade plugin.
WEB_SERVICE_NAMES: Tuple[str, ...] = ("webtrade.service", "webtrade2.service")

#: Service that hosts the messaging gateway (may be user- or system-scoped).
GATEWAY_SERVICE_NAMES: Tuple[str, ...] = ("hermes-gateway.service",)

#: Command lines that identify a gateway process.
GATEWAY_CMD_MARKERS: Tuple[str, ...] = (
    "hermes_cli.main gateway run",
    "hermes_cli.main gateway",
    "gateway run",
)

#: Env vars that point a service at a specific plugin/runtime tree.
TREE_ENV_VARS: Tuple[str, ...] = (
    "HERMES_PYTHON_SRC_ROOT",
    "HERMES_BUNDLED_PLUGINS",
    "HERMES_SRC_ROOT",
)

#: systemd properties that must be distinguished from one another.
SERVICE_PROPERTIES: Tuple[str, ...] = (
    "LoadState",
    "ActiveState",
    "SubState",
    "MainPID",
    "ExecStart",
    "WorkingDirectory",
    "FragmentPath",
)


class AmbiguousEnvironment(RuntimeError):
    """Raised when the effective runtime cannot be determined reliably.

    Carries the structured reasons so the CLI prints them verbatim instead
    of guessing a tree and deploying into the wrong one.
    """

    def __init__(self, reasons: Sequence[str], partial: Optional["EffectiveEnvironment"] = None):
        self.reasons = list(reasons)
        self.partial = partial
        super().__init__("; ".join(self.reasons))


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class ProcessInfo:
    """A running process, reduced to what matters for plugin resolution."""

    pid: int
    argv: List[str] = field(default_factory=list)
    cmdline: str = ""
    exe: Optional[Path] = None
    cwd: Optional[Path] = None
    pythonpath: Optional[str] = None
    pythonpath_entries: List[Path] = field(default_factory=list)
    venv: Optional[Path] = None
    environ: Dict[str, str] = field(default_factory=dict)
    unit: Optional[str] = None

    @property
    def argv0(self) -> Optional[str]:
        """``argv[0]`` — the interpreter path *as invoked*.

        For a virtualenv this is ``<venv>/bin/python``, a symlink to the base
        interpreter.  It is the only reliable source of the virtualenv
        context, because ``/proc/<pid>/exe`` resolves the symlink away.
        """
        return self.argv[0] if self.argv else None

    def to_dict(self) -> Dict[str, object]:
        return {
            "pid": self.pid,
            "argv0": self.argv0,
            "cmdline": self.cmdline,
            "exe": str(self.exe) if self.exe else None,
            "cwd": str(self.cwd) if self.cwd else None,
            "pythonpath": self.pythonpath,
            "pythonpath_entries": [str(p) for p in self.pythonpath_entries],
            "venv": str(self.venv) if self.venv else None,
            "unit": self.unit,
        }


@dataclass
class ServiceInfo:
    """A systemd unit, with its states kept distinct.

    ``load_state``   -- ``loaded`` (installed) vs ``not-found`` (absent).
    ``active_state`` -- ``active`` / ``inactive`` / ``failed`` / ...
    A unit that is *installed but inactive* is still a valid deployment
    target, so the two states are never collapsed.
    """

    unit: str
    scope: str = "system"  # "system" | "user"
    load_state: str = "not-found"
    active_state: str = "unknown"
    sub_state: str = "unknown"
    main_pid: Optional[int] = None
    exec_start: Optional[str] = None
    exec_start_path: Optional[str] = None
    working_directory: Optional[str] = None
    fragment_path: Optional[str] = None

    @property
    def installed(self) -> bool:
        return self.load_state == "loaded"

    @property
    def active(self) -> bool:
        return self.active_state == "active"

    def to_dict(self) -> Dict[str, object]:
        return {
            "unit": self.unit,
            "scope": self.scope,
            "load_state": self.load_state,
            "active_state": self.active_state,
            "sub_state": self.sub_state,
            "main_pid": self.main_pid,
            "exec_start": self.exec_start,
            "exec_start_path": self.exec_start_path,
            "working_directory": self.working_directory,
            "fragment_path": self.fragment_path,
            "installed": self.installed,
            "active": self.active,
        }


@dataclass
class ModuleResolution:
    """Where one module name actually resolves, and by what rule."""

    module: str
    origin: Optional[Path]
    source: str  # "hermes-root" | "pythonpath" | "env:VAR" | "venv" | "workdir" | "unresolved"

    def to_dict(self) -> Dict[str, object]:
        return {
            "module": self.module,
            "origin": str(self.origin) if self.origin else None,
            "source": self.source,
        }


@dataclass
class EffectiveEnvironment:
    """Everything the installer needs to know about the live system."""

    gateway: Optional[ProcessInfo] = None
    gateway_service: Optional[ServiceInfo] = None
    interpreter: Optional[Path] = None
    venv: Optional[Path] = None
    plugin_root: Optional[Path] = None
    hermes_root: Optional[Path] = None
    resolutions: List[ModuleResolution] = field(default_factory=list)
    services: Dict[str, ServiceInfo] = field(default_factory=dict)
    web_plugin_roots: Dict[str, Optional[Path]] = field(default_factory=dict)
    ambiguities: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def is_ambiguous(self) -> bool:
        return bool(self.ambiguities)

    def to_dict(self) -> Dict[str, object]:
        return {
            "gateway": self.gateway.to_dict() if self.gateway else None,
            "gateway_service": self.gateway_service.to_dict() if self.gateway_service else None,
            "interpreter": str(self.interpreter) if self.interpreter else None,
            "venv": str(self.venv) if self.venv else None,
            "plugin_root": str(self.plugin_root) if self.plugin_root else None,
            "hermes_root": str(self.hermes_root) if self.hermes_root else None,
            "resolutions": [r.to_dict() for r in self.resolutions],
            "services": {k: v.to_dict() for k, v in self.services.items()},
            "web_plugin_roots": {k: (str(v) if v else None) for k, v in self.web_plugin_roots.items()},
            "ambiguities": list(self.ambiguities),
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def _read_proc(pid: int) -> Optional[ProcessInfo]:
    """Read ``/proc/<pid>`` into a :class:`ProcessInfo`, or None."""
    proc_dir = Path("/proc") / str(pid)
    if not proc_dir.is_dir():
        return None
    try:
        raw_cmdline = (proc_dir / "cmdline").read_bytes()
    except OSError:
        return None
    argv = [p.decode("utf-8", "replace") for p in raw_cmdline.split(b"\0") if p]
    if not argv:
        return None

    exe: Optional[Path] = None
    try:
        exe = Path(os.readlink(str(proc_dir / "exe")))
    except OSError:
        exe = None

    cwd: Optional[Path] = None
    try:
        cwd = Path(os.readlink(str(proc_dir / "cwd")))
    except OSError:
        cwd = None

    environ: Dict[str, str] = {}
    try:
        raw = (proc_dir / "environ").read_bytes()
        for item in raw.split(b"\0"):
            if not item:
                continue
            key, _, value = item.decode("utf-8", "replace").partition("=")
            environ[key] = value
    except OSError:
        pass

    pythonpath = environ.get("PYTHONPATH")
    entries = [Path(p) for p in pythonpath.split(os.pathsep) if p] if pythonpath else []

    return ProcessInfo(
        pid=pid,
        argv=argv,
        cmdline=" ".join(argv),
        exe=exe,
        cwd=cwd,
        pythonpath=pythonpath,
        pythonpath_entries=entries,
        venv=Path(environ["VIRTUAL_ENV"]) if environ.get("VIRTUAL_ENV") else None,
        environ=environ,
    )


def _iter_pids() -> List[int]:
    """Every readable pid on this host (best effort)."""
    pids: List[int] = []
    try:
        for entry in os.listdir("/proc"):
            if entry.isdigit():
                pids.append(int(entry))
    except OSError:
        return []
    return sorted(pids)


def find_gateway_candidates() -> List[ProcessInfo]:
    """All processes whose command line looks like the Hermes gateway."""
    out: List[ProcessInfo] = []
    for pid in _iter_pids():
        info = _read_proc(pid)
        if info is None:
            continue
        if any(marker in info.cmdline for marker in GATEWAY_CMD_MARKERS):
            out.append(info)
    return out


def find_gateway_process() -> Optional[ProcessInfo]:
    """Return the running Hermes gateway process, if any.

    When several candidates match, the one whose command line carries
    ``gateway run`` wins; a genuine tie is left to the caller to report.
    """
    candidates = find_gateway_candidates()
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    for info in candidates:
        if "gateway run" in info.cmdline:
            return info
    return candidates[0]


# ---------------------------------------------------------------------------
# Interpreter / virtualenv resolution
# ---------------------------------------------------------------------------


def venv_root_from_interpreter(path: Optional[Path]) -> Optional[Path]:
    """Derive the virtualenv root that owns *path*.

    ``<venv>/bin/python`` -> ``<venv>``, whether or not it is a symlink.
    Returns None when *path* is a base interpreter outside any venv.
    """
    if path is None:
        return None
    candidate = Path(path)
    parts = candidate.parts
    if len(parts) >= 2 and parts[-2] == "bin":
        root = Path(*parts[:-2])
        if (root / "pyvenv.cfg").is_file() or (root / "lib").is_dir():
            return root
    return None


def _looks_like_python(path: Optional[Path]) -> bool:
    if path is None:
        return False
    name = Path(path).name
    return name.startswith("python")


def resolve_interpreter(
    gateway: Optional[ProcessInfo],
    hermes_root: Optional[Path],
    service: Optional[ServiceInfo] = None,
) -> Tuple[Optional[Path], Optional[Path], List[str]]:
    """Resolve the interpreter and virtualenv the gateway actually runs.

    Returns ``(interpreter, venv, notes)``.

    Order:

    1. the gateway's **argv[0]** — the interpreter path *as invoked*.  This
       is the virtualenv's own ``bin/python``, even though
       ``/proc/<pid>/exe`` resolves the symlink to the base interpreter and
       would lose the virtualenv context.
    2. the gateway service unit's **ExecStart** path, when the unit hosts
       the gateway.
    3. an in-tree virtualenv under *hermes_root*.
    4. the current interpreter — reported as a note, because the caller must
       confirm it.

    A base interpreter with no virtualenv is a legitimate layout, but it
    means every dependency must land in that interpreter's site-packages.
    """
    notes: List[str] = []

    if gateway is not None:
        argv0 = gateway.argv0
        if argv0 and _looks_like_python(Path(argv0)):
            resolved = Path(argv0)
            if not resolved.is_absolute():
                resolved = Path("/") / str(resolved).lstrip("/")
            venv = venv_root_from_interpreter(resolved)
            if venv is None:
                venv = gateway.venv
            if gateway.exe is not None and venv is not None:
                base = venv_root_from_interpreter(gateway.exe)
                if base is None and gateway.exe != resolved:
                    notes.append(
                        f"gateway argv[0]={resolved} but /proc/pid/exe={gateway.exe} "
                        "(virtualenv symlink to the base interpreter); using argv[0]"
                    )
            return resolved, venv, notes

        if gateway.venv is not None:
            candidate = gateway.venv / "bin" / "python"
            if candidate.is_file():
                return candidate, gateway.venv, notes
        notes.append("gateway pid found but its interpreter could not be read")

    if service is not None and service.exec_start_path:
        candidate = Path(service.exec_start_path)
        if candidate.is_file() and _looks_like_python(candidate):
            venv = venv_root_from_interpreter(candidate)
            notes.append(
                f"interpreter taken from {service.unit} ExecStart ({candidate}); "
                "no running gateway process was found"
            )
            return candidate, venv, notes

    if hermes_root is not None:
        for rel in (Path("venv") / "bin" / "python", Path(".venv") / "bin" / "python"):
            candidate = hermes_root / rel
            if candidate.is_file():
                venv = venv_root_from_interpreter(candidate) or hermes_root / "venv"
                notes.append(
                    f"no running gateway found; falling back to the in-tree virtualenv ({candidate})"
                )
                return candidate, venv, notes

    notes.append(
        "no running gateway, no usable service ExecStart and no in-tree virtualenv; "
        "using the current interpreter — confirm this is the gateway's environment"
    )
    return Path(sys.executable), venv_root_from_interpreter(Path(sys.executable)), notes


# ---------------------------------------------------------------------------
# systemd service discovery
# ---------------------------------------------------------------------------


def _systemctl_env() -> Dict[str, str]:
    child_env = dict(os.environ)
    child_env.setdefault("XDG_RUNTIME_DIR", "/run/user/0")
    return child_env


def _parse_exec_start(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse systemd's ``ExecStart`` property.

    systemd renders it as ``{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3
    -m hermes_cli.main gateway run ; ... }``.  Returns
    ``(path, human_readable_argv)``.
    """
    if not raw:
        return None, None
    path: Optional[str] = None
    argv: List[str] = []
    for match in re.finditer(r"(path=([^;]+))|(argv\[\]=([^;]+))", raw):
        if match.group(2):
            path = match.group(2).strip()
        elif match.group(4):
            argv.extend(match.group(4).strip().split())
    if path is None and argv:
        path = argv[0]
    return path, (" ".join(argv) if argv else None)


def query_service(unit: str, scope: str = "system") -> ServiceInfo:
    """Read one systemd unit's state.

    ``scope`` is ``"system"`` or ``"user"``.  All properties are read in a
    single ``systemctl show`` call so they are consistent with each other.
    """
    info = ServiceInfo(unit=unit, scope=scope)
    cmd = ["systemctl"]
    if scope == "user":
        cmd.append("--user")
    cmd += ["show", unit]
    for prop in SERVICE_PROPERTIES:
        cmd += ["-p", prop]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=20, env=_systemctl_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return info
    for line in (proc.stdout or "").splitlines():
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key == "LoadState":
            info.load_state = value or "not-found"
        elif key == "ActiveState":
            info.active_state = value or "unknown"
        elif key == "SubState":
            info.sub_state = value or "unknown"
        elif key == "MainPID":
            info.main_pid = int(value) if value.isdigit() and value != "0" else None
        elif key == "ExecStart":
            path, argv = _parse_exec_start(value)
            info.exec_start_path = path
            info.exec_start = argv or (value or None)
        elif key == "WorkingDirectory":
            info.working_directory = value or None
        elif key == "FragmentPath":
            info.fragment_path = value or None
    return info


def discover_service(unit: str) -> Optional[ServiceInfo]:
    """Find *unit* in the system scope, then the user scope.

    A unit that is *installed but inactive* counts as found — its
    ``FragmentPath`` proves the installation exists even though
    ``ActiveState`` is not ``active``.
    """
    for scope in ("system", "user"):
        info = query_service(unit, scope=scope)
        if info.installed:
            return info
    return None


def discover_services(units: Sequence[str]) -> Dict[str, ServiceInfo]:
    """Discover several units, keeping every distinguishable state."""
    out: Dict[str, ServiceInfo] = {}
    for unit in units:
        found = discover_service(unit)
        if found is None:
            out[unit] = ServiceInfo(unit=unit, scope="system", load_state="not-found")
        else:
            out[unit] = found
    return out


# ---------------------------------------------------------------------------
# Module resolution
# ---------------------------------------------------------------------------


def hermes_install_root_from_gateway(gateway: Optional[ProcessInfo]) -> Optional[Path]:
    """Derive the Hermes INSTALL ROOT the gateway imports from.

    Hermes' entry points insert ``<install root>`` at ``sys.path[0]``.  The
    root is the parent of the ``hermes_cli`` package directory that the
    gateway's own import path resolves to — which is where
    ``plugins/trade`` actually lives.

    This is what makes the detection independent of a hardcoded install
    path: the answer comes from the running process.
    """
    if gateway is None:
        return None
    for entry in gateway.pythonpath_entries:
        # A PYTHONPATH entry that holds hermes_cli IS the install root.
        if (entry / "hermes_cli" / "__init__.py").is_file():
            return entry
    # The gateway's INTERPRETER is the authoritative source: Hermes runs
    # <install-root>/venv/bin/python, so the install root is its grandparent.
    # /proc/<pid>/exe is NOT usable here — it resolves the venv symlink to
    # the base interpreter and loses the install root entirely.
    for candidate in (gateway.argv0, str(gateway.exe) if gateway.exe else None):
        if not candidate:
            continue
        path = Path(candidate)
        parts = path.parts
        for i, part in enumerate(parts):
            if part == "venv" and i > 0:
                root = Path(*parts[:i])
                if (root / "hermes_cli" / "__init__.py").is_file():
                    return root
    # The gateway's own cwd is the Hermes home, not the install root.
    return None


def resolve_module_origin(
    module: str,
    *,
    gateway: Optional[ProcessInfo] = None,
    hermes_root: Optional[Path] = None,
    interpreter: Optional[Path] = None,
    service: Optional[ServiceInfo] = None,
) -> ModuleResolution:
    """Resolve *module* the way the running gateway would.

    The rules mirror what Hermes actually does, in this order:

    1. the **Hermes install root** at ``sys.path[0]`` — what
       ``hermes_cli/main.py`` and ``gateway/run.py`` insert, and what beats
       ``PYTHONPATH``;
    2. the gateway's ``PYTHONPATH`` entries;
    3. a tree pointed at by a tree env var;
    4. the virtualenv root;
    5. the service's ``WorkingDirectory``.

    Resolution *searches* candidate roots rather than importing in the
    current interpreter, because the current interpreter's ``sys.path`` is
    not necessarily the gateway's.
    """
    candidates: List[Tuple[Path, str]] = []

    if hermes_root is not None:
        candidates.append((hermes_root, "hermes-root"))
    if gateway is not None:
        for entry in gateway.pythonpath_entries:
            candidates.append((entry, "pythonpath"))
        for var in TREE_ENV_VARS:
            value = gateway.environ.get(var)
            if value:
                candidates.append((Path(value), f"env:{var}"))
    if interpreter is not None:
        venv = venv_root_from_interpreter(interpreter)
        if venv is not None:
            candidates.append((venv, "venv"))
    if service is not None and service.working_directory:
        candidates.append((Path(service.working_directory), "workdir"))

    parts = module.split(".")
    for root, source in candidates:
        candidate = root.joinpath(*parts).with_suffix(".py")
        if candidate.is_file():
            return ModuleResolution(module=module, origin=candidate, source=source)
        pkg = root.joinpath(*parts)
        if (pkg / "__init__.py").is_file():
            return ModuleResolution(module=module, origin=pkg / "__init__.py", source=source)

    return ModuleResolution(module=module, origin=None, source="unresolved")


def resolve_plugin_root(resolutions: Sequence[ModuleResolution]) -> Optional[Path]:
    """Derive the effective ``plugins/trade`` directory from resolutions.

    ``.../plugins/trade/wizard.py``    -> ``.../plugins/trade``
    ``.../plugins/trade/__init__.py``  -> ``.../plugins/trade``

    Returns None when the origin does not sit under a ``plugins/trade``
    directory — the caller must then treat the tree as unknown rather than
    guessing.
    """
    for res in resolutions:
        if res.module != "plugins.trade.wizard" or res.origin is None:
            continue
        origin = Path(res.origin)
        candidate = origin.parent
        if candidate.name != "trade":
            return None
        if candidate.parent.name != "plugins":
            return None
        return candidate
    return None


# ---------------------------------------------------------------------------
# Top-level detection
# ---------------------------------------------------------------------------


def detect_effective_environment(
    *,
    hermes_root: Optional[Path] = None,
) -> EffectiveEnvironment:
    """Detect the effective runtime the installer must target.

    Never raises for ordinary "nothing running" states — those are reported
    as notes.  Ambiguity is recorded in ``env.ambiguities``; call
    :func:`require_effective_environment` to turn it into an exception.
    """
    env = EffectiveEnvironment()
    env.hermes_root = hermes_root

    # The install root that shadows the PYTHONPATH is derived from the
    # RUNNING GATEWAY, not from a hardcoded path.  When the caller named a
    # root explicitly it wins; otherwise the gateway's own tree is used.
    derived_root = hermes_install_root_from_gateway(find_gateway_process())
    effective_root = hermes_root if hermes_root is not None else derived_root
    env.hermes_root = effective_root
    if hermes_root is None and derived_root is not None:
        env.notes.append(
            f"install root derived from the running gateway: {derived_root}"
        )

    gateway_candidates = find_gateway_candidates()
    gateway = find_gateway_process()
    env.gateway = gateway

    services = discover_services(list(GATEWAY_SERVICE_NAMES) + list(WEB_SERVICE_NAMES))
    env.services = services

    gateway_service: Optional[ServiceInfo] = None
    for unit in GATEWAY_SERVICE_NAMES:
        svc = services.get(unit)
        if svc is not None and svc.installed:
            gateway_service = svc
            break
    env.gateway_service = gateway_service

    if len(gateway_candidates) > 1:
        roots = set()
        for cand in gateway_candidates:
            res = resolve_module_origin(
                "plugins.trade.wizard",
                gateway=cand,
                hermes_root=effective_root,
                interpreter=Path(cand.argv0) if cand.argv0 else None,
            )
            roots.add(str(resolve_plugin_root([res])))
        if len(roots) > 1:
            env.ambiguities.append(
                "multiple Hermes gateway processes resolve plugins.trade to different trees ("
                + ", ".join(sorted(roots))
                + ") — stop the extra instance or pass --hermes-root explicitly"
            )

    interpreter, venv, notes = resolve_interpreter(gateway, effective_root, gateway_service)
    env.interpreter = interpreter
    env.venv = venv
    env.notes.extend(notes)

    for module in PLUGIN_MODULE_PROBES:
        res = resolve_module_origin(
            module,
            gateway=gateway,
            hermes_root=effective_root,
            interpreter=interpreter,
            service=gateway_service,
        )
        env.resolutions.append(res)

    env.plugin_root = resolve_plugin_root(env.resolutions)
    if env.plugin_root is None:
        env.ambiguities.append(
            "could not determine the effective plugins/trade directory — no running gateway, "
            "no Hermes install root, and no resolvable plugins.trade.wizard"
        )

    for unit in WEB_SERVICE_NAMES:
        svc = services.get(unit)
        root: Optional[Path] = None
        if svc is not None and svc.installed:
            proc = _read_proc(svc.main_pid) if svc.main_pid else None
            res = resolve_module_origin(
                "plugins.trade.wizard",
                gateway=proc,
                hermes_root=None,
                interpreter=Path(proc.argv0) if proc and proc.argv0 else None,
                service=svc,
            )
            root = resolve_plugin_root([res])
            if root is None:
                env.notes.append(
                    f"{unit}: installed (LoadState={svc.load_state}, ActiveState={svc.active_state}) "
                    "but its plugins/trade tree could not be resolved"
                )
        elif svc is not None:
            env.notes.append(
                f"{unit}: not installed (LoadState={svc.load_state}); no runtime tree"
            )
        env.web_plugin_roots[unit] = root

    if env.plugin_root is not None:
        for unit, root in env.web_plugin_roots.items():
            if root is not None and root != env.plugin_root:
                env.notes.append(
                    f"{unit} loads a different plugins/trade tree ({root}); "
                    "sync it too or that surface keeps running stale code"
                )

    return env


def require_effective_environment(
    *,
    hermes_root: Optional[Path] = None,
) -> EffectiveEnvironment:
    """Detect the environment and FAIL EXPLICITLY when it is ambiguous.

    This is the entry point the installer must use: it never returns an
    environment whose plugin root or interpreter is unknown.
    """
    env = detect_effective_environment(hermes_root=hermes_root)
    if env.is_ambiguous:
        raise AmbiguousEnvironment(env.ambiguities, env)
    if env.plugin_root is None:
        raise AmbiguousEnvironment(
            ["effective plugins/trade directory is unknown; refusing to deploy to an assumed location"],
            env,
        )
    if env.interpreter is None:
        raise AmbiguousEnvironment(
            [
                "effective Python interpreter is unknown; refusing to install "
                "dependencies into an assumed environment"
            ],
            env,
        )
    return env


__all__ = [
    "AGENT_MODULE_PREFIX",
    "AmbiguousEnvironment",
    "EffectiveEnvironment",
    "ModuleResolution",
    "PLUGIN_MODULE_PROBES",
    "ProcessInfo",
    "SERVICE_PROPERTIES",
    "ServiceInfo",
    "WEB_SERVICE_NAMES",
    "detect_effective_environment",
    "discover_service",
    "discover_services",
    "find_gateway_candidates",
    "hermes_install_root_from_gateway",
    "find_gateway_process",
    "query_service",
    "require_effective_environment",
    "resolve_interpreter",
    "resolve_module_origin",
    "resolve_plugin_root",
    "venv_root_from_interpreter",
]
