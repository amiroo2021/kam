#!/usr/bin/env python3
"""Install a versioned product alongside the running root Hermes gateway.

The thin wrapper, progress helpers and kamlib filesystem/Hermes primitives are
from KAM 4cc0d126199b2f89bb8a8f82f7fa249d2ccefabc. The release scripts are not used.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import shutil
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from installer.light_discovery import Systemd, discover, need
from installer.light_files import Cutover, desired, safe_parents, stamp
from installer.light_git import checkout, git, metadata, select, verify_source

ROLES = ("telegram", "webtrade", "webtrade2")
BACKEND = "kam-trade-backend.service"


def say(msg: str = "") -> None:
    print(msg, flush=True)


def step(msg: str) -> None:
    say(f"==> {msg}")


def arguments(argv=None):
    p = argparse.ArgumentParser(description="Lightweight existing-Hermes product installer")
    p.add_argument("action", choices=("install", "update", "verify"))
    p.add_argument("--hermes-root")
    p.add_argument("--hermes-home")
    p.add_argument(
        "--gateway-scope", choices=("auto", "system", "user", "root-user"), default="auto"
    )
    p.add_argument(
        "--frontends",
        help="all or comma-separated telegram,webtrade,webtrade2 (update preserves selection)",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--skip-deps",
        action="store_true",
        help="verify preprovisioned release environments instead of installing",
    )
    p.add_argument(
        "--no-restart", action="store_true", help="install pending files only; no service changes"
    )
    p.add_argument("--tag", help="exact compatible update tag")
    p.add_argument("--wheel-cache", type=Path)
    p.add_argument("--reuse-from", type=Path, metavar="PAIR",
                   help="prefer a trusted product/worker pair under this product’s releases/<sha> or envs/<name>")
    return p.parse_args(argv)


def workers(ctx):
    # The operator clone may be older than the fetched tag. Import worker code
    # and all template/lock paths from the exact staged Git tree, not the clone.
    import installer

    installer.__path__ = [str(ctx.source / "installer")]
    sys.path.insert(0, str(ctx.source))
    sys.path.insert(1, str(ctx.source / "installer"))
    from installer import light_deps, light_gateway, light_units

    return light_deps, light_units, light_gateway


def writer_fence(ctx, names, manager):
    # Known writer entrypoints only. Never disable or migrate a foreign service.
    possible = {
        "webtrade",
        "webtrade2",
        "trade-web",
        "kam-trade-backend",
        "kam-socket-hermes-gateway",
        *(f"kam-{flavor}-{role}" for flavor in ("classic", "socket") for role in ROLES),
    }
    for scope in ("system", "user"):
        if (
            scope == "user"
            and isinstance(manager, Systemd)
            and not Path("/run/user/0/bus").exists()
        ):
            # Even with the manager offline, enabled user units can return next boot.
            for name in possible | {n.removesuffix(".service") for n in names}:
                for home in (
                    Path("/root/.config/systemd/user"),
                    Path("/etc/systemd/user"),
                    Path("/usr/lib/systemd/user"),
                ):
                    need(
                        not os.path.lexists(home / (name + ".service"))
                        and not list(home.glob("*.wants/" + name + ".service")),
                        "conflicting root-user writer: " + name,
                    )
            continue
        for name in sorted({n + ".service" for n in possible} | set(names)):
            if scope == "system" and name in names:
                continue
            row = manager.show(scope, name)
            need(
                row["LoadState"] in ("not-found", "masked")
                and row["ActiveState"] == "inactive"
                and row["UnitFileState"] not in ("enabled", "enabled-runtime"),
                "conflicting writer unit: " + scope + "/" + name,
            )


def owned_state(ctx, names, manager, old):
    writer_fence(ctx, names, manager)
    states = {}
    for name in names:
        need(re.fullmatch(r"[a-z0-9][a-z0-9_.-]*\.service", name), "invalid product service name")
        path = ctx.unit_dir / name
        row = manager.show("system", name)
        need(
            not row["DropInPaths"]
            and (not row["FragmentPath"] or row["FragmentPath"] == str(path)),
            "foreign service definition: " + name,
        )
        need(
            row["LoadState"] == "not-found"
            or (str(path) in old.get("owned", {}) and row["LoadState"] == "loaded"),
            "foreign service: " + name,
        )
        need(
            row["ActiveState"] in ("active", "inactive", "failed")
            and row["UnitFileState"] in ("", "enabled", "disabled", "not-found"),
            "ambiguous service state: " + name,
        )
        states["system", name] = (row["ActiveState"] == "active", row["UnitFileState"] == "enabled")
    if "telegram" in ctx.roles:
        gw = (ctx.gateway_scope, ctx.gateway_unit)
        row = manager.show(*gw)
        states[gw] = (row["ActiveState"] == "active", row["UnitFileState"] == "enabled")
        need(states[gw][0], "gateway stopped during discovery")
    return states


def readiness(manager, check):
    deadline = time.monotonic() + (60 if isinstance(manager, Systemd) else 0)
    while True:
        try:
            return check()
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def live(ctx, manager, names, units, plugin):
    for name in names:
        row = manager.show("system", name)
        need(
            row["ActiveState"] == "active" and row["UnitFileState"] == "enabled",
            "unit not active/enabled: " + name,
        )
    if "telegram" in ctx.roles:
        row = manager.show(ctx.gateway_scope, ctx.gateway_unit)
        need(row["ActiveState"] == "active", "gateway inactive")
        plugin.verify_running(ctx, int(row["MainPID"]))
    units.verify(ctx)


def context(args, repo, fs, gw, product, sha, roles):
    need(re.fullmatch("[a-f0-9]{40}", sha), "invalid Git revision")
    base = fs / "opt" / product
    release = base / "releases" / sha
    return SimpleNamespace(
        **vars(gw),
        product=product,
        base=base,
        release=release,
        current=base / "current",
        repo=release / "source",
        source=release / "source",
        venv=release / "product",
        worker_venv=release / "worker",
        revision=sha,
        roles=roles,
        config_dir=fs / "etc" / product,
        state_dir=fs / "var/lib" / product,
        unit_dir=fs / "etc/systemd/system",
        skip_deps=args.skip_deps,
    )


def inspect_record(ctx, old):
    need(
        ctx.current.is_symlink() and ctx.current.readlink() == ctx.release,
        "foreign or changed current release",
    )
    need(
        old.get("product") == ctx.product and old["gateway"] == binding(ctx),
        "installed product/gateway binding mismatch",
    )
    verify_source(ctx)
    for path, expected in old["owned"].items():
        p = Path(path)
        safe_parents(p)
        need(stamp(p) == expected, "owned file changed: " + path)


def binding(ctx):
    return [
        str(ctx.hermes_root),
        str(ctx.hermes_home),
        ctx.gateway_scope,
        ctx.gateway_unit,
        str(ctx.gateway_python),
    ]


def confirm_gateway(scope, unit):
    need(sys.stdin.isatty(), "gateway activation requires an interactive root terminal; use --no-restart to stage")
    answer = input(f"Stop and restart the existing {scope} {unit}? Type RESTART to continue: ")
    need(answer.strip() == "RESTART", "gateway restart not approved; no service changed")


def execute(args, repo, fs, manager, gw, adapters=workers, confirm=None):
    product = metadata(repo)["product"]
    base = fs / "opt" / product
    record = base / "installed.json"
    safe_parents(record)
    need(
        not record.is_symlink()
        and (
            not record.exists()
            or (
                record.is_file()
                and record.stat().st_uid == os.geteuid()
                and record.stat().st_mode & 0o777 == 0o600
                and record.stat().st_nlink == 1
            )
        ),
        "unsafe installation receipt",
    )
    old = json.loads(record.read_text()) if record.is_file() else {}
    roles = tuple(
        old.get("roles", ROLES)
        if not args.frontends
        else ROLES
        if args.frontends == "all"
        else args.frontends.split(",")
    )
    need(
        roles and set(roles) <= set(ROLES) and len(roles) == len(set(roles)),
        "invalid frontend selection",
    )
    need(
        not old or tuple(old["roles"]) == roles,
        "changing installed frontends requires an explicit migration",
    )
    need(not args.tag or args.action == "update", "--tag requires update")
    prev = None
    tag = None
    if old:
        prev = context(args, repo, fs, gw, product, old["revision"], roles)
        inspect_record(prev, old)
    else:
        need(args.action == "install", "no lightweight installation; use install.sh")
        need(not os.path.lexists(base / "current"), "unowned current path")
        if base.exists():
            need(
                not {p.name for p in base.iterdir()} - {"releases", "envs"},
                "unowned existing product layout; migration required",
            )
    if args.action == "update":
        sha, tag = select(repo, old, args.tag)
    elif args.action == "verify":
        sha = old["revision"]
    else:
        sha = git(repo, "rev-parse", "HEAD")
        need(not old or old["revision"] == sha, "different revision installed; use update.sh")
    ctx = context(args, repo, fs, gw, product, sha, roles)
    step(
        f"{args.action} {product} {tag or sha} via {gw.gateway_scope}/{gw.gateway_unit}; profile {gw.hermes_home}"
    )
    if args.dry_run:
        # Resolve the advertised target but never fetch, initialize custody or write a unit.
        # Use the calling checkout's service inventory until the candidate exists locally.
        planning = SimpleNamespace(**vars(ctx))
        planning.source = ctx.source if prev and prev.revision == sha else repo
        _, units, plugin = adapters(planning)
        if "telegram" in roles:
            mode = plugin.preflight(planning)
            say(f"Telegram host compatibility checked ({mode or 'supported'}) with {planning.source}; "
                "staged target is checked before provisioning.")
        names = units.service_names(planning)
        owned_state(ctx, names, manager, old)
        say(
            f"Release: {ctx.release}; gateway Python: {ctx.gateway_python}; frontends: {','.join(roles)}"
        )
        say("Product units: " + (", ".join(names) or "(none)"))
        say("Dry run: no files or services changed; dependency and runtime probes not run.")
        return
    if args.action == "verify" or (old and old["revision"] == sha and not old["pending"]):
        deps, units, plugin = adapters(ctx)
        owned_state(ctx, units.service_names(ctx), manager, old)
        if "telegram" in roles:
            plugin.preflight(ctx)
        deps.verify(ctx.release)
        if "telegram" in roles:
            plugin.verify(ctx)
        need(not old["pending"], "activation pending; rerun without --no-restart")
        live(ctx, manager, units.service_names(ctx), units, plugin)
        say("Verified installed release and selected running frontends.")
        return
    safe_parents(ctx.source)
    same = old.get("revision") == sha
    new_release = False
    new_source = False
    keep_stage = False
    retain_pair = False
    try:
        if not same:
            if ctx.release.exists():
                need(
                    {p.name for p in ctx.release.iterdir()} == {"product", "worker"}
                    and all(not (ctx.release / p).is_symlink() for p in ("product", "worker")),
                    "foreign or existing release directory",
                )
            else:
                ctx.release.mkdir(parents=True, mode=0o755)
                new_release = True
            new_source = True
            checkout(repo, ctx.source, sha, tag)
            candidate = metadata(ctx.source)
            need(
                candidate["product"] == product
                and (not tag or tag == "v" + candidate["release_series"]),
                "tag metadata/product mismatch",
            )
        verify_source(ctx)
        deps, units, plugin = adapters(ctx)
        if "telegram" in roles:
            pkg = ctx.hermes_home / "plugins" / (ctx.product + "-gateway")
            need(old or not os.path.lexists(pkg), "foreign profile plugin directory: " + str(pkg))
            plugin.preflight(ctx)
        if new_release and not args.skip_deps:
            deps.prepare(ctx.release, ctx.gateway_python, wheel_cache=args.wheel_cache,
                         reuse_from=args.reuse_from)
            retain_pair = all(not (ctx.release/r).is_symlink() for r in ("product", "worker"))
        else:
            # A pending release or an intact preprovisioned target is not ours to replace.
            # Verify in place; rollback may only remove source created on this attempt.
            try:
                deps.verify(ctx.release)
            except Exception as exc:
                if not new_release and not same:
                    raise RuntimeError(f"Occupied target {ctx.release} failed dependency verification: {exc}; "
                                       "left untouched. Supply an empty target for fresh provisioning.") from exc
                raise
            say(f"Verified existing product and Apex worker environments in {ctx.release}")
        units.preflight(ctx)
        names = list(units.service_names(ctx))
        files = dict(units.plan(ctx))
        shared = set()
        shared_before = {}
        if "telegram" in roles:
            shared = set(plugin.shared_paths(ctx))
            shared_before = {p: stamp(p) for p in shared}
            edits = plugin.plan(ctx)
            need(not (files.keys() & edits.keys()), "overlapping service/plugin file plan")
            files.update(edits)
        owned = {}
        plans = {}
        trusted_backend = fs / "etc/kam-trade-backend"
        allowed = (ctx.unit_dir, ctx.hermes_home, ctx.hermes_root, ctx.config_dir, trusted_backend)
        for path, value in files.items():
            safe_parents(path)
            need(
                any(path.is_relative_to(d) and path != d for d in allowed)
                and path.name != ".env"
                and not path.name.endswith((".db", ".sqlite", ".sqlite3")),
                "unsafe managed path: " + str(path),
            )
            if path.is_relative_to(ctx.config_dir):
                if os.path.lexists(path):
                    need(not path.is_symlink() and path.is_file(), "unsafe existing config")
                    continue
            elif path in shared:
                need(
                    not path.is_symlink()
                    and (
                        path.is_relative_to(ctx.hermes_root) or path.is_relative_to(ctx.hermes_home)
                    ),
                    "unsafe shared path",
                )
            else:
                need(
                    not os.path.lexists(path) or str(path) in old.get("owned", {}),
                    "refusing foreign file: " + str(path),
                )
                owned[str(path)] = desired(value)
            plans[path] = value
        need(
            set(old.get("owned", {})) <= set(owned),
            "release drops owned files; explicit migration required",
        )
        states = owned_state(ctx, names, manager, old)
        gwkey = (ctx.gateway_scope, ctx.gateway_unit)
        active_product = any(states["system", n][0] for n in names)
        need(
            not args.no_restart
            or not (active_product or (prev and not old["pending"] and "telegram" in roles)),
            "cannot cut over running product with --no-restart",
        )
        plans[ctx.current] = ctx.release
        receipt = {
            "product": product,
            "revision": sha,
            "deployment": secrets.token_hex(16),
            "version": metadata(ctx.source)["release_series"],
            "gateway": binding(ctx),
            "roles": roles,
            "pending": args.no_restart,
            "owned": owned,
        }
        plans[record] = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode()
        if confirm is not None and not args.no_restart and gwkey in states:
            confirm(*gwkey)
        tx = Cutover(base)
        attempted = set()
        reload_attempted = False

        def act(key, verb):
            attempted.add(key)
            manager.act(key[0], verb, key[1])

        try:
            for path in plans:
                tx.save(path)
            need(
                all(tx.original[p][0] == value for p, value in shared_before.items()),
                "shared configuration changed during planning",
            )
            if not args.no_restart:
                if prev and (active_product or (gwkey in states and not old["pending"])):
                    units.quiesce(prev)
                # Classic: hold direct admission lock while its frontends stop.
                classic_guard = (
                    units.maintenance(prev)
                    if prev and ctx.product == "kam" and not old["pending"]
                    else nullcontext()
                )
                with classic_guard:
                    if gwkey in states:
                        act(gwkey, "stop")
                    for name in reversed(names):
                        if states["system", name][0]:
                            if name == BACKEND:
                                with units.maintenance(prev):
                                    act(("system", name), "stop")
                            else:
                                act(("system", name), "stop")
            # Initialize custody exactly once, after quiescence. Never back up or rewind it.
            units.prepare_custody(ctx, fresh=not bool(old))
            for path, value in plans.items():
                if path != record:
                    tx.write(
                        path,
                        value,
                        0o600
                        if path.is_relative_to(ctx.config_dir)
                        or path.name == "config.yaml"
                        or path.is_relative_to(trusted_backend)
                        else 0o644,
                    )
            if "telegram" in roles:
                plugin.verify(ctx)
            if not args.no_restart:
                reload_attempted = True
                manager.act("system", "daemon-reload")
                for name in names:
                    act(("system", name), "enable")
                    act(("system", name), "start")
                    if name == BACKEND:
                        readiness(manager, lambda: units.verify_backend(ctx))
                if gwkey in states:
                    act(gwkey, "start")
                readiness(manager, lambda: live(ctx, manager, names, units, plugin))
            tx.write(record, plans[record], 0o600)
        except BaseException:
            # Stop only processes we touched. Disable new units before removing definitions.
            try:
                for key in reversed(list(states)):
                    if key not in attempted:
                        continue
                    now = manager.show(*key)
                    if now["ActiveState"] == "active":
                        if key == ("system", BACKEND):
                            # Never stop an acquired/live writer to make rollback succeed.
                            with units.maintenance(ctx):
                                manager.act(key[0], "stop", key[1])
                        else:
                            manager.act(key[0], "stop", key[1])
                    if key != gwkey and not states[key][1] and now["UnitFileState"] == "enabled":
                        manager.act(key[0], "disable", key[1])
                tx.restore()
                if reload_attempted:
                    manager.act("system", "daemon-reload")
                for key, (active, enabled) in states.items():
                    if key not in attempted:
                        continue
                    if (
                        key != gwkey
                        and enabled
                        and manager.show(*key)["UnitFileState"] != "enabled"
                    ):
                        manager.act(key[0], "enable", key[1])
                    if active:
                        manager.act(key[0], "start", key[1])
                    row = manager.show(*key)
                    need(
                        (row["ActiveState"] == "active", row["UnitFileState"] == "enabled")
                        == (active, enabled),
                        "service restoration failed: " + key[1],
                    )
            except BaseException as exc:
                keep_stage = True
                raise RuntimeError(
                    f"restoration incomplete; private originals retained at {tx.backup}: {exc}"
                ) from exc
            tx.close()
            raise
        keep_stage = True
        tx.close()
        say(
            "Files staged; activation pending (--no-restart)."
            if args.no_restart
            else "Installed and verified selected running frontends."
        )
    except BaseException:
        if not keep_stage:
            if new_release and not retain_pair:
                shutil.rmtree(ctx.release)
            elif new_source and ctx.source.exists():
                shutil.rmtree(ctx.source)
                if retain_pair:
                    say(f"Retained verified product + Apex worker for retry: {ctx.release}")
        raise


def main(argv=None):
    args = arguments(argv)
    need(os.geteuid() == 0, "run from an independent root shell")
    manager = Systemd()
    gw = discover(args, manager)
    if Path(sys.executable).absolute() != gw.gateway_python:
        os.execv(
            gw.gateway_python,
            [str(gw.gateway_python), "-IB", str(Path(__file__).resolve()), *sys.argv[1:]],
        )
    if args.action != "verify" and not args.no_restart and not args.dry_run:
        need(
            not any(
                line.split("/")[-1].strip() == gw.gateway_unit
                or ("/" + gw.gateway_unit + "/") in line
                for line in Path("/proc/self/cgroup").read_text().splitlines()
            ),
            "run outside the gateway service cgroup in an independent root shell",
        )
    # Lock an existing directory, not an attacker-controlled lock file. Dry run creates nothing.
    fd = os.open("/opt", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        execute(args, REPO_ROOT, Path("/"), manager, gw, confirm=confirm_gateway)
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 -- CLI refusal boundary
        sys.exit(f"refused: {exc}")
