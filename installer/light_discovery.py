"""Active root gateway discovery, using the original KAM Hermes signatures."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

from installer.kamlib import InstallError, looks_like_hermes_root


def need(condition, message):
    if not condition:
        raise InstallError(message)


class Systemd:
    def run(self, scope, *args, check=True):
        env = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": "/root",
            "LC_ALL": "C",
            "SYSTEMD_COLORS": "0",
        }
        if scope == "user":
            env.update(
                XDG_RUNTIME_DIR="/run/user/0", DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/0/bus"
            )
        return subprocess.run(
            ["/usr/bin/systemctl", "--" + scope, *args],
            env=env,
            text=True,
            capture_output=True,
            check=check,
            timeout=120,
        )

    def gateways(self, scope):
        result = self.run(
            scope,
            "list-units",
            "--all",
            "--plain",
            "--no-legend",
            "--no-pager",
            "hermes-gateway*.service",
            check=False,
        )
        if result.returncode and scope == "user" and not Path("/run/user/0/bus").exists():
            return []  # No root user manager on this machine.
        result.check_returncode()
        return [
            s.split()[0]
            for s in result.stdout.splitlines()
            if s.split() and re.fullmatch(r"hermes-gateway(?:[-@][\w.-]+)?\.service", s.split()[0])
        ]

    def show(self, scope, name):
        fields = (
            "LoadState,ActiveState,SubState,UnitFileState,MainPID,User,FragmentPath,DropInPaths"
        )
        res = self.run(scope, "show", "--all", "--property=" + fields, name, check=False)
        row = dict(s.split("=", 1) for s in res.stdout.splitlines() if "=" in s)
        need(
            (res.returncode == 0 or row.get("LoadState") == "not-found")
            and all(k in row for k in fields.split(",")),
            "cannot establish unit state: " + name,
        )
        return row

    def act(self, scope, verb, *args):
        self.run(scope, verb, *args)


def discover(args, manager, proc_root=Path("/proc")):
    scopes = ("system", "user")
    wanted = "user" if args.gateway_scope == "root-user" else args.gateway_scope
    active = []
    for scope in scopes:
        for unit in manager.gateways(scope):
            state = manager.show(scope, unit)
            if state["ActiveState"] == "active" and int(state["MainPID"]) > 0:
                active.append((scope, unit, state))
    need(len(active) <= 1, "multiple active root gateways; explicit scope cannot override a competing poller")
    matches = []
    for scope, unit, state in active:
        if wanted not in ("auto", scope):
            continue
        proc = proc_root / state["MainPID"]
        need(
            proc.stat().st_uid == 0 and state.get("User", "") in ("", "root", "0"),
            "non-root gateway unsupported",
        )
        argv = [os.fsdecode(x) for x in (proc / "cmdline").read_bytes().split(b"\0") if x]
        env = dict(
            x.split("=", 1)
            for x in (proc / "environ").read_bytes().decode(errors="surrogateescape").split("\0")
            if "=" in x
        )
        exe = (proc / "exe").resolve(strict=True)
        candidates = [Path(argv[0])] if argv else []
        if env.get("VIRTUAL_ENV"):
            candidates.append(Path(env["VIRTUAL_ENV"]) / "bin/python")
        candidates += [exe]
        python = next(
            (
                p
                for p in candidates
                if p.is_absolute()
                and re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", p.name)
                and p.exists()
                and p.samefile(exe)
            ),
            None,
        )
        need(python is not None, f"cannot identify running gateway Python for {unit}")
        roots = []
        for start in [
            python,
            (proc / "cwd").resolve(),
            *(Path(a) for a in argv if a.startswith("/")),
            *(Path(a) for a in env.get("PYTHONPATH", "").split(":") if a.startswith("/")),
        ]:
            for p in (start, *start.parents):
                if looks_like_hermes_root(p):
                    roots.append(p.resolve())
                    break
        roots = list(dict.fromkeys(roots))
        need(len(roots) <= 1, "conflicting Hermes roots in gateway process")
        if args.hermes_root:
            root = Path(args.hermes_root).resolve()
            need(looks_like_hermes_root(root), "invalid explicit Hermes root")
            if roots and root != roots[0]:
                continue
        else:
            need(roots, "cannot discover active Hermes root; specify --hermes-root")
            root = roots[0]
        home = Path(env.get("HERMES_HOME") or Path(env.get("HOME", "/root")) / ".hermes")
        profile = env.get("HERMES_PROFILE")
        for i, a in enumerate(argv):
            if a in ("-p", "--profile") and i + 1 < len(argv):
                profile = argv[i + 1]
            if a.startswith("--profile="):
                profile = a.split("=", 1)[1]
        if profile and profile != "default":
            need(re.fullmatch(r"[A-Za-z0-9_-]+", profile), "invalid active profile")
            if home.parts[-2:] != ("profiles", profile):
                home = home / "profiles" / profile
        need(
            home.is_absolute() and home.is_dir(), "cannot identify running Hermes profile directory"
        )
        if args.hermes_home and Path(args.hermes_home).resolve() != home.resolve():
            continue
        matches.append(
            SimpleNamespace(
                gateway_scope=scope,
                gateway_unit=unit,
                gateway_fragment=Path(state["FragmentPath"]) if state.get("FragmentPath") else None,
                gateway_python=python,
                hermes_root=root,
                hermes_home=home.resolve(),
            )
        )
    need(
        len(matches) == 1,
        "expected one active root Hermes gateway matching scope/root/profile; found "
        + str(len(matches)),
    )
    return matches[0]
