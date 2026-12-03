"""Capability-aware KAM installer dispatcher.

This module is the entry point for ./install.sh, ./verify.sh, and
./uninstall.sh. It dispatches to per-capability installers based on the
CLI flags:

  --trade            install/verify/uninstall the /trade capability


No flags = TRADE ONLY (locked backward-compatibility policy, Decision 1).

Critical contract: the dispatcher and capability installers MUST take
explicit ``--hermes-root PATH`` and use ``HERMES_HOME`` for state. The two
are conceptually independent. The Hermes root is the installed
application tree (e.g. /usr/local/lib/hermes-agent); the Hermes home
is the persistent user state (e.g. ~/.hermes).

Argument handling:

  --help            print usage, exit 0, ZERO mutation.
  --dry-run         plan and print actions, ZERO mutation.
  --hermes-root     explicit Hermes root override.
  --hermes-home     explicit Hermes home override.
  <unknown>         print error, exit non-zero, ZERO mutation.

No-flag behavior: TRADE ONLY (Decision 1). Applies ONLY when genuinely
no capability flag was provided, not when parsing failed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

sys.path.insert(0, str(Path(__file__).resolve().parent))

from capabilities import (  # noqa: E402
    CAPABILITY_FLAGS,
    INSTALLER_VERSION,
    KAM_VERSION,
    KNOWN_CAPABILITIES,
    RETIRED_CAPABILITIES,
    SCHEMA_VERSION,
    any_capability_installed,
    capability_dir,
    capability_folder_consistent,
    install_state_path,
    is_installed,
    is_no_flag,
    legacy_trade_state_dir,
    load_manifest,
    migrate_legacy_kam_trade,
    parse_capability_flags,
    resolve_hermes_home,
    resolve_hermes_root,
    save_manifest,
    set_capability,
    clear_capability,
)


# Recognized non-capability flags. Anything outside this set is rejected.
RECOGNIZED_FLAGS = {
    "--trade",
    "--hermes-root", "--hermes-home",
    "--dry-run", "--help", "-h",
    "--systemd-dir",
    "--no-restart", "--skip-deps", "--purge-state",
    "--action",

}


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def _parse_args(argv: List[str], action: str) -> argparse.Namespace:
    """Parse CLI args with strict unknown-option rejection.

    ``--help`` and ``-h`` are intercepted BEFORE argparse so we don't
    print an argparse-generated usage and we can exit cleanly with 0.

    ``--dry-run`` is a boolean flag we capture explicitly.

    Unknown options raise SystemExit(2) with a clear error and perform
    NO filesystem mutation. The capability flags are extracted BEFORE
    the standard parser so we can also handle ``--hermes-root VALUE``
    pairs and capability pairs without surprises.
    """
    # Pre-check: help flag short-circuit (exits with 0).
    if "--help" in argv or "-h" in argv:
        _print_usage(action)
        raise SystemExit(0)
    # Pre-check: any unknown flag → error + exit 2, zero mutation.
    # We treat flags-with-values pairs (``--hermes-root PATH``,
    # ``--hermes-home PATH``, ``--systemd-dir DIR``) as a single token.
    # Iterate in pairs so that ``--hermes-root /path`` doesn't flag
    # ``/path`` as an unknown option.
    flags_with_value = {"--hermes-root", "--hermes-home", "--systemd-dir", "--action"}
    skip_next = False
    for a in argv:
        if skip_next:
            skip_next = False
            continue
        if a in RECOGNIZED_FLAGS:
            if a in flags_with_value:
                skip_next = True
            continue
        if "=" in a and a.split("=", 1)[0] in RECOGNIZED_FLAGS:
            continue
        if a in ("--capture", "--verbose", "-v", "-q"):
            continue
        print(f"ERROR: unknown option: {a!r}", file=sys.stderr)
        print(f"Run '{Path(sys.argv[0]).name} --help' for usage.", file=sys.stderr)
        raise SystemExit(2)
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name if sys.argv else f"installer.{action}",
        add_help=False,
    )
    parser.add_argument("--trade", action="store_true")

    parser.add_argument("--hermes-root", default=None)
    parser.add_argument("--hermes-home", default=None)
    parser.add_argument("--systemd-dir", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-restart", action="store_true")
    parser.add_argument("--skip-deps", action="store_true")
    parser.add_argument("--purge-state", action="store_true")

    parser.add_argument("--action", default=action)
    return parser.parse_args(argv)


def _print_usage(action: str) -> None:
    print(f"KAM installer v{INSTALLER_VERSION} (kam {KAM_VERSION})")
    print()
    print(f"Usage: {Path(sys.argv[0]).name if sys.argv else f'installer.{action}'} [options]")
    print()
    print("Capabilities (at least one required for non-help invocations):")
    print("  --trade              install/verify/uninstall the /trade capability")

    print("  (no capability flag = TRADE ONLY, legacy compat)")
    print()
    print("Target paths:")
    print("  --hermes-root PATH   installed application tree (default /usr/local/lib/hermes-agent)")
    print("  --hermes-home PATH   persistent state directory (default ~/.hermes)")
    print("  --systemd-dir DIR    systemd unit directory (default /etc/systemd/system)")
    print()
    print("Behavior:")
    print("  --dry-run            plan only, zero mutation")
    print("  --no-restart         install but don't start/restart services")
    print("  --skip-deps          skip pip dependency install")
    print("  --purge-state        uninstall: also remove capability-owned state")
    print("  --help, -h           show this help and exit 0 (zero mutation)")
    print()
    print("Exit codes: 0=ok, 2=usage error, 1=action error.")


def _resolve_capabilities(args: argparse.Namespace) -> List[str]:
    """Apply Decision 1: no-flag = TRADE ONLY.

    Requires that args has been validated (unknown flags rejected).
    """
    caps: List[str] = []
    if args.trade:
        caps.append("trade")

    if not caps:
        caps = ["trade"]  # Decision 1: legacy no-flag = trade
    return [c for c in KNOWN_CAPABILITIES if c in caps]


def _print_banner(action: str, capabilities: List[str], hermes_root: Path, hermes_home: Path, dry_run: bool) -> None:
    label = ",".join(capabilities) if capabilities else "trade (legacy)"
    suffix = " (DRY RUN, no mutations)" if dry_run else ""
    print(f"KAM installer v{INSTALLER_VERSION} (kam {KAM_VERSION}) -- action={action} capabilities=[{label}]{suffix}")
    print(f"  hermes_root: {hermes_root}")
    print(f"  hermes_home: {hermes_home}")


# ---------------------------------------------------------------------------
# Action: install
# ---------------------------------------------------------------------------

def cmd_install(args: argparse.Namespace) -> int:
    """Dispatch ./install.sh."""
    caps = _resolve_capabilities(args)
    hermes_root = resolve_hermes_root(args.hermes_root)
    hermes_home = resolve_hermes_home() if args.hermes_home is None else Path(args.hermes_home).expanduser()
    dry_run = bool(args.dry_run)
    _print_banner("install", caps, hermes_root, hermes_home, dry_run)
    print(f"  known capabilities: {', '.join(KNOWN_CAPABILITIES.keys())}")

    # Lazy imports (avoid pulling capability modules unless needed).
    from installer_shared import install_shared as _install_shared
    from install_trade_capability import run as run_trade


    # Migrate legacy .kam-trade/ directory if present (once per install).
    if not dry_run:
        legacy_payload = migrate_legacy_kam_trade(hermes_home)
        if legacy_payload is not None:
            print(f"migrated legacy {legacy_trade_state_dir(hermes_home)} → retired")
    else:
        legacy_dir = legacy_trade_state_dir(hermes_home)
        if legacy_dir.is_dir():
            print(f"DRY: would migrate legacy {legacy_dir} → retired")

    # Effective runtime detection. The tree that is written and the
    # interpreter that receives the dependencies are BOTH decided from the
    # running system, not assumed:
    #   * Giant  — the install tree shadows the PYTHONPATH runtime dir, so a
    #     deploy into the runtime dir leaves the gateway on stale agents.
    #   * Contabo — dependencies installed into the tools interpreter leave
    #     every SDK-backed agent failing to import.
    from environment import AmbiguousEnvironment, require_effective_environment

    try:
        effective = require_effective_environment(hermes_root=hermes_root)
    except AmbiguousEnvironment as exc:
        print("ERROR: the effective runtime could not be determined:", file=sys.stderr)
        for reason in exc.reasons:
            print(f"  - {reason}", file=sys.stderr)
        print(
            "Refusing to deploy to an assumed location. Pass --hermes-root "
            "explicitly, or stop the conflicting gateway instance.",
            file=sys.stderr,
        )
        if not dry_run:
            return 1
        effective = None

    deps_record: dict = {"action": "skipped", "reason": "skip-deps" if args.skip_deps else None}
    if not args.skip_deps and effective is not None:
        try:
            from install_trade import install_dependencies as _install_dependencies
        except Exception:
            from install_trade import install_dependencies as _install_dependencies

        try:
            # The interpreter the GATEWAY runs — not the tools python.
            python_exe = effective.interpreter
            print(f"dependencies: python={python_exe} (gateway environment)")
            if effective.venv:
                print(f"dependencies: virtualenv={effective.venv}")
            deps_record = _install_dependencies(python_exe, dry_run)
            print(f"dependencies: {deps_record.get('action')}")
        except Exception as exc:
            print(f"ERROR: dependency install failed: {exc}", file=sys.stderr)
            print(
                "Hint: if the Hermes venv has no pip, run:\n"
                f"  {effective.interpreter} -m ensurepip --upgrade\n"
                f"  {effective.interpreter} -m pip install --upgrade pip\n"
                "Then re-run install. To install agent files/wiring without SDKs:\n"
                "  ./install.sh --trade --hermes-root "
                f"{hermes_root} --skip-deps",
                file=sys.stderr,
            )
            if not dry_run:
                return 1
            deps_record = {"action": "error", "error": str(exc)}

    # Runtime synchronisation. The existing installer copies the payload into
    # the tree named by --hermes-root, which is NOT necessarily the tree the
    # gateway imports. Synchronise every tree the live surfaces actually
    # import, so the running gateway cannot keep stale agents (Giant).
    runtime_record: dict = {"action": "skipped"}
    if effective is not None:
        try:
            from runtime_sync import sync_plugin_tree as _sync_plugin_tree

            repo_root = Path(__file__).resolve().parent.parent
            # A LIVE root is any tree the running system actually serves:
            # the gateway's own plugins/trade tree, or a web service's tree.
            # An install into an ISOLATED root (a test install, a staging
            # root) must not write into ANY of them — the live trees are
            # resolved from the RUNNING services, so syncing them
            # unconditionally makes a test run overwrite PRODUCTION agents
            # with whatever the repo happens to contain.
            live_roots = _live_runtime_roots(
                plugin_root=effective.plugin_root,
                web_plugin_roots=effective.web_plugin_roots,
            )
            requested_root = Path(hermes_root).resolve() if hermes_root is not None else None
            sync_live_trees = _should_sync_live_trees(requested_root, live_roots)
            targets = []
            if effective.plugin_root is not None:
                tree = effective.plugin_root.parent.parent
                if sync_live_trees:
                    targets.append(tree)
                else:
                    print(
                        f"runtime sync: skipping live gateway tree {tree} "
                        f"(installing into {requested_root}, which is not a live root)"
                    )
            for web_root in effective.web_plugin_roots.values():
                if web_root is None:
                    continue
                tree = web_root.parent.parent
                if not sync_live_trees:
                    print(
                        f"runtime sync: skipping live web tree {tree} "
                        f"(installing into {requested_root}, which is not a live root)"
                    )
                    continue
                if tree not in targets:
                    targets.append(tree)
            sync_reports = []
            for tree in targets:
                rep = _sync_plugin_tree(repo_root, tree, dry_run=dry_run)
                sync_reports.append(rep)
                verb = "would sync" if dry_run else "synced"
                print(
                    f"runtime sync: {verb} {tree} "
                    f"(copied={len(rep.get('copied') or [])}, "
                    f"removed={len(rep.get('removed') or [])}, "
                    f"preserved={len(rep.get('preserved') or [])})"
                )
                for err in rep.get("errors") or []:
                    print(f"  ERROR: {err}", file=sys.stderr)
            runtime_record = {"action": "synced", "targets": [str(t) for t in targets],
                              "reports": sync_reports}
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: runtime synchronisation failed: {exc}", file=sys.stderr)
            if not dry_run:
                return 1
            runtime_record = {"action": "error", "error": str(exc)}

    # Shared core (idempotent).
    shared_record = _install_shared(
        argv=[], hermes_root=hermes_root, hermes_home=hermes_home,
        capabilities=caps, dry_run=dry_run,
    )
    # Per-capability install.
    results: List[dict] = []
    systemd_dir = Path(args.systemd_dir) if args.systemd_dir else Path("/etc/systemd/system")
    # Phase 2.13.11 — make the resolved systemd_dir visible to the
    # capability installer so it can stage unit files. The
    # capability installer reads this from ``shared``; the empty
    # string means "skip systemd unit installation" (used by
    # tests that don't want a real /etc/systemd/system write).
    shared_record["systemd_dir"] = str(systemd_dir)
    for cap in caps:
        if cap == "trade":
            res = run_trade(
                argv=[], hermes_root=hermes_root, hermes_home=hermes_home,
                shared=shared_record, dry_run=dry_run,
            )
        else:
            raise SystemExit(f"unknown capability: {cap}")
        results.append(res)

    # Telegram adapter dispatch seams + plugins.enabled (REQUIRED for
    # /trade to work on a fresh Hermes install). Payload copy
    # alone is not enough — the adapter must route slash/callback/text.
    from adapter_wiring import apply_adapter_wiring as _apply_adapter_wiring

    wiring = _apply_adapter_wiring(
        hermes_root=hermes_root,
        hermes_home=hermes_home,
        capabilities=caps,
        dry_run=dry_run,
    )
    if not wiring.get("ok", False):
        print(f"ERROR: Telegram adapter wiring failed: {wiring.get('error') or wiring}", file=sys.stderr)
        if not dry_run:
            return 1
    else:
        patched = sum(1 for p in wiring.get("patches") or [] if p.get("action") in ("patched", "would-patch"))
        already = sum(1 for p in wiring.get("patches") or [] if p.get("action") in ("already-installed", "native-present"))
        print(f"adapter wiring: {patched} applied, {already} already present; config={wiring.get('config')}")

    if dry_run:
        # Zero mutation. Just print the plan.
        print()
        print("DRY RUN COMPLETE -- zero mutations performed.")
        return 0

    # Update combined manifest atomically.
    manifest = load_manifest(hermes_home)
    for cap, res in zip(caps, results):
        set_capability(manifest, cap, res)
    manifest["shared"] = shared_record
    manifest["runtime"] = runtime_record
    manifest["adapter_wiring"] = {
        "capabilities": caps,
        "patches": wiring.get("patches") or [],
        "config": wiring.get("config"),
        "command_menu": wiring.get("command_menu"),
    }
    manifest["dependencies"] = deps_record
    save_manifest(hermes_home, manifest)
    print(f"manifest: {install_state_path(hermes_home)}")
    print(f"OK -- installed: {', '.join(caps)}")

    # Reload gateway so /trade seams + plugins.enabled take effect.
    restart_record: dict = {"action": "skipped", "reason": "not-attempted"}
    if not args.no_restart:
        try:
            from install_trade import restart_gateway as _restart_gateway
        except Exception:
            from install_trade import restart_gateway as _restart_gateway  # type: ignore
        try:
            restart_record = _restart_gateway(
                dry_run=False,
                no_restart=False,
                hermes_root=hermes_root,
            )
            print(f"gateway restart: {restart_record.get('action')} method={restart_record.get('method')}")
        except Exception as exc:
            print(f"ERROR: gateway restart failed: {exc}", file=sys.stderr)
            print("Run manually: hermes gateway restart", file=sys.stderr)
            # Install itself succeeded; still surface restart failure as non-zero
            # so operators notice /trade won't load until restart.
            return 2
    else:
        print("gateway restart: skipped (--no-restart)")
        restart_record = {"action": "skipped", "reason": "no-restart-flag"}

    # Persist restart outcome on the manifest for audit.
    try:
        manifest = load_manifest(hermes_home)
        manifest["restart"] = restart_record
        save_manifest(hermes_home, manifest)
    except Exception:
        pass
    return 0


# ---------------------------------------------------------------------------
# Action: verify
# ---------------------------------------------------------------------------

def cmd_verify(args: argparse.Namespace) -> int:
    """Dispatch ./verify.sh."""
    caps = _resolve_capabilities(args)
    hermes_root = resolve_hermes_root(args.hermes_root)
    hermes_home = resolve_hermes_home() if args.hermes_home is None else Path(args.hermes_home).expanduser()
    dry_run = bool(args.dry_run)
    _print_banner("verify", caps, hermes_root, hermes_home, dry_run)

    from verify_shared import run as run_verify_shared
    from verify_trade_capability import run as verify_trade

    from adapter_wiring import verify_adapter_wiring

    systemd_dir = Path(args.systemd_dir) if args.systemd_dir else Path("/etc/systemd/system")

    shared_ok = run_verify_shared(
        argv=[], hermes_root=hermes_root, hermes_home=hermes_home,
        capabilities=caps, dry_run=dry_run,
    )
    failed: List[str] = []
    if not shared_ok:
        failed.append("shared")
    for cap in caps:
        if cap == "trade":
            ok = verify_trade(
                argv=[],
                hermes_root=hermes_root,
                hermes_home=hermes_home,
                systemd_dir=systemd_dir,
            )

        else:
            raise SystemExit(f"unknown capability: {cap}")
        if not ok:
            failed.append(cap)

    # Layer B: Telegram adapter dispatch must actually be wired. Payload
    # presence alone is not enough (Lodo fresh-install regression).
    print("==> verify telegram adapter wiring")
    wire_ok, wire_msgs = verify_adapter_wiring(hermes_root=hermes_root, capabilities=caps)
    for msg in wire_msgs:
        print(f"    {msg}")
    if not wire_ok:
        failed.append("adapter_wiring")

    # Layer C: BotCommand publication (plugins.enabled + menu capacity).
    from adapter_wiring import verify_command_menu_publication

    print("==> verify telegram command menu publication")
    menu_ok, menu_msgs = verify_command_menu_publication(
        hermes_home=hermes_home, capabilities=caps
    )
    for msg in menu_msgs:
        print(f"    {msg}")
    if not menu_ok:
        failed.append("command_menu")

    # Layer D: the RUNTIME the gateway actually imports. The layers above
    # answer "is the payload present and wired?"; this layer answers "is the
    # tree the gateway imports current, do the agents import, does the
    # /trade keyboard offer every exchange, and is the running gateway still
    # holding the previous modules?" (Giant + Contabo production failures).
    print("==> verify runtime layer")
    from verify_runtime import run as run_verify_runtime

    repo_root = Path(__file__).resolve().parent.parent
    try:
        runtime_ok = run_verify_runtime(repo_root=repo_root, hermes_root=hermes_root)
    except Exception as exc:  # noqa: BLE001
        print(f"    [FAIL] runtime verification error: {type(exc).__name__}: {exc}")
        runtime_ok = False
    if not runtime_ok:
        failed.append("runtime")

    if failed:
        print(f"VERIFY FAILED: {', '.join(failed)}")
        return 1
    print(f"OK -- verified: {', '.join(caps)}")
    return 0


# ---------------------------------------------------------------------------
# Action: uninstall
# ---------------------------------------------------------------------------

def cmd_uninstall(args: argparse.Namespace) -> int:
    """Dispatch ./uninstall.sh."""
    caps = _resolve_capabilities(args)
    hermes_root = resolve_hermes_root(args.hermes_root)
    hermes_home = resolve_hermes_home() if args.hermes_home is None else Path(args.hermes_home).expanduser()
    dry_run = bool(args.dry_run)
    purge = bool(args.purge_state)
    _print_banner("uninstall", caps, hermes_root, hermes_home, dry_run)

    from uninstall_trade_capability import run as uninstall_trade

    from uninstall_shared import run as uninstall_shared
    from adapter_wiring import remove_adapter_wiring
    from capabilities import is_installed as _is_installed

    results: List[dict] = []
    systemd_dir = Path(args.systemd_dir) if args.systemd_dir else Path("/etc/systemd/system")
    for cap in reversed(caps):
        if cap == "trade":
            res = uninstall_trade(
                argv=[],
                hermes_root=hermes_root,
                hermes_home=hermes_home,
                dry_run=dry_run,
                systemd_dir=systemd_dir,
            )

        else:
            raise SystemExit(f"unknown capability: {cap}")
        results.append(res)

    # Compute remaining capabilities after this uninstall (from current
    # manifest, minus the ones being removed).
    remaining = []
    for known in KNOWN_CAPABILITIES:
        if known in caps:
            continue
        if _is_installed(hermes_home, known):
            remaining.append(known)

    wiring = remove_adapter_wiring(
        hermes_root=hermes_root,
        capabilities=caps,
        remaining_capabilities=remaining,
        dry_run=dry_run,
    )
    print(f"adapter unwiring: {wiring.get('patches')}")

    if dry_run:
        print()
        print("DRY RUN COMPLETE -- zero mutations performed.")
        return 0

    if not wiring.get("ok", True):
        print(f"ERROR: adapter unwiring failed: {wiring.get('error')}", file=sys.stderr)
        return 1

    manifest = load_manifest(hermes_home)
    for cap in caps:
        clear_capability(manifest, cap)
    # Clear any retired capability left behind in a manifest written by an
    # older installer (e.g. a stale ``fibo: true``). It owns nothing that is
    # still installed, and leaving it marked installed would make
    # ``installed_capabilities``/``verify`` report a capability that no
    # longer exists.
    for retired in RETIRED_CAPABILITIES:
        if manifest.get("capabilities", {}).get(retired):
            clear_capability(manifest, retired)
    save_manifest(hermes_home, manifest)
    if not any_capability_installed(hermes_home):
        uninstall_shared(
            argv=[], hermes_root=hermes_root, hermes_home=hermes_home,
            dry_run=False,
        )
    print(f"manifest: {install_state_path(hermes_home)}")
    print(f"OK -- uninstalled: {', '.join(caps)}")
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _live_runtime_roots(
    *,
    plugin_root: Optional[Path],
    web_plugin_roots: Dict[str, Optional[Path]],
) -> Set[Path]:
    """Return the trees the RUNNING system actually serves.

    A live root is any tree a running process imports ``plugins/trade``
    from: the gateway's own tree, or a web service's tree.  The live roots
    are resolved from the RUNNING services, NOT from ``--hermes-root``.
    """
    roots: Set[Path] = set()
    if plugin_root is not None:
        roots.add(Path(plugin_root).parent.parent.resolve())
    for web_root in (web_plugin_roots or {}).values():
        if web_root is not None:
            roots.add(Path(web_root).parent.parent.resolve())
    return roots


def _should_sync_live_trees(
    requested_root: Optional[Path],
    live_roots: Set[Path],
) -> bool:
    """Decide whether the live runtime trees may be synced.

    An install into an ISOLATED root (a test install, a staging tree) must
    never write into a live tree: the live trees are resolved from the
    running system, so syncing them unconditionally makes a test run
    overwrite the PRODUCTION agents with whatever the repo happens to
    contain.  An install with no explicit root targets the live system, and
    an install whose explicit root IS a live root is a live deploy.
    """
    if requested_root is None:
        return True
    return Path(requested_root).resolve() in live_roots


def main(argv: List[str]) -> int:
    """Dispatch based on the action (install/verify/uninstall)."""
    action = "install"
    script = Path(sys.argv[0]).name if sys.argv else ""
    if script.endswith("verify.sh") or "verify" in script:
        action = "verify"
    elif script.endswith("uninstall.sh") or "uninstall" in script:
        action = "uninstall"
    for i, a in enumerate(argv):
        if a == "--action" and i + 1 < len(argv):
            action = argv[i + 1]
    args = _parse_args(argv, action)
    if action == "install":
        return cmd_install(args)
    elif action == "verify":
        return cmd_verify(args)
    elif action == "uninstall":
        return cmd_uninstall(args)
    else:
        print(f"unknown action: {action}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))