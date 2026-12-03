"""Runtime verification layer for ``./verify.sh --trade``.

The existing verifiers answer "is the payload present and wired?".  This
module answers the questions that the two production failures showed were
unanswered:

* **Is the installed runtime the one the gateway actually imports?**  A tree
  can be present, complete and byte-identical to the repository and STILL be
  the wrong tree — the Giant failure.  The check resolves the module the
  running gateway resolves.
* **Do the exchange agents actually import?**  Payload presence is not import
  success — the Contabo failure.  The check imports every agent with the
  effective interpreter.
* **Does the ``/trade`` keyboard actually offer every exchange?**  The
  button list is what the user sees.
* **Is the running gateway still holding the previous modules?**  A gateway
  that started before the sync keeps the old bytecode.
* **Are ``/trade`` and ``/tradespot`` separately registered?**

Every check is read-only.  Nothing here writes, installs or restarts.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import environment as ENV  # noqa: E402
import runtime_sync as RS  # noqa: E402


def _git_head(repo_root: Path) -> Optional[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _source_commit_matches(repo_root: Path, plugin_root: Path) -> Dict[str, Any]:
    """Compare the installed tree against the repository's committed source.

    Reports the committed head, whether the installed tree's files match the
    committed blobs, and how many differ.  A tree that does not match is
    stale with respect to the repository.
    """
    head = _git_head(repo_root)
    result: Dict[str, Any] = {"repo_head": head, "matched": 0, "differing": [], "error": None}
    if head is None:
        result["error"] = "could not read the repository HEAD"
        return result
    src_tree = repo_root / "plugins" / "trade"
    if not src_tree.is_dir():
        result["error"] = f"repository has no plugins/trade: {src_tree}"
        return result
    for root, dirs, files in __import__("os").walk(src_tree):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if not name.endswith(".py"):
                continue
            src = Path(root) / name
            rel = src.relative_to(src_tree)
            dst = plugin_root / rel
            if not dst.is_file():
                result["differing"].append(str(rel))
                continue
            if src.read_bytes() == dst.read_bytes():
                result["matched"] += 1
            else:
                result["differing"].append(str(rel))
    return result


def _check_tree(
    label: str,
    plugin_root: Path,
    interpreter: Path,
    repo_root: Optional[Path],
) -> Tuple[List[str], Dict[str, Any]]:
    """Run every tree-scoped check against one tree.

    Returns ``(failures, detail)``.
    """
    failures: List[str] = []
    detail: Dict[str, Any] = {"label": label, "tree": str(plugin_root)}

    if repo_root is not None:
        consistency = _source_commit_matches(repo_root, plugin_root)
        detail["consistency"] = consistency
        if consistency.get("error"):
            print(f"    [FAIL] {label}: {consistency['error']}")
            failures.append(f"{label}:repository-consistency")
        else:
            differing = list(consistency.get("differing") or [])
            if differing:
                print(f"    [FAIL] {label}: {len(differing)} file(s) differ from the repository:")
                for rel in differing[:12]:
                    print(f"        {rel}")
                failures.append(f"{label}:repository-consistency")
            else:
                print(f"    [ok] {label}: all {consistency.get('matched')} files match the repository")

    imports: Dict[str, Any] = RS.verify_agent_imports(plugin_root, interpreter)
    detail["imports"] = imports
    expected = list(imports.get("expected") or [])
    failed_agents = list(imports.get("failed") or [])
    if failed_agents:
        for name in failed_agents:
            err = (imports.get("agents") or {}).get(name, {}).get("error") or ""
            print(f"    [FAIL] {label}: agent failed to import: {name}")
            for line in str(err).splitlines()[-4:]:
                print(f"        {line}")
        failures.append(f"{label}:agent-imports")
    else:
        print(f"    [ok] {label}: all {len(expected)} exchange agents import")

    # Which desk serves which venue is authoritative: the two wizards
    # discover agents by DIFFERENT filename patterns and they overlap.
    # An agent file whose declared name disagrees with its filename
    # exchange (e.g. x_hyperliquid_spot_agent.py declares
    # name="hyperliquid") is served by the SPOT desk, not the trade desk.
    # Comparing the trade keyboard against EVERY discovered agent file
    # reports a false failure for such a file, so each agent is checked
    # against the keyboard that actually serves it.
    partitions: Dict[str, Any] = RS.discover_desk_partitions(plugin_root, interpreter)
    detail["partitions"] = partitions
    trade_exchanges = set(partitions.get("trade") or [])
    spot_exchanges = set(partitions.get("spot") or [])
    if not partitions.get("ok"):
        print(f"    [FAIL] {label}: desk partitions could not be resolved: {partitions.get('error')}")
        failures.append(f"{label}:trade-keyboard")
        partitions = {}

    keyboard: Dict[str, Any] = RS.verify_trade_keyboard(plugin_root, interpreter)
    detail["keyboard"] = keyboard
    kb_exchanges = list(keyboard.get("exchanges") or [])
    if not keyboard.get("ok"):
        print(f"    [FAIL] {label}: /trade keyboard could not be rendered: {keyboard.get('error')}")
        failures.append(f"{label}:trade-keyboard")
    else:
        # Every venue the TRADE desk serves must appear in /trade.
        missing = sorted(trade_exchanges - set(kb_exchanges))
        # Every venue the SPOT desk serves must NOT appear in /trade
        # unless it is also a trade venue (azverse/hyperliquid/mexc
        # legitimately serve both).
        spot_only = sorted(spot_exchanges - trade_exchanges)
        leaked = sorted(set(spot_only) & set(kb_exchanges))
        if missing:
            print(f"    [FAIL] {label}: exchanges missing from the /trade keyboard: {missing}")
            failures.append(f"{label}:trade-keyboard")
        elif leaked:
            print(f"    [FAIL] {label}: spot-only exchanges present in the /trade keyboard: {leaked}")
            failures.append(f"{label}:trade-keyboard")
        else:
            print(f"    [ok] {label}: /trade keyboard offers all {len(kb_exchanges)} exchanges")
            print(f"        {' '.join(kb_exchanges)}")

    spot_keyboard: Dict[str, Any] = RS.verify_tradespot_keyboard(plugin_root, interpreter)
    detail["spot_keyboard"] = spot_keyboard
    spot_kb = list(spot_keyboard.get("exchanges") or [])
    if not spot_keyboard.get("ok"):
        print(f"    [FAIL] {label}: /tradespot keyboard could not be rendered: {spot_keyboard.get('error')}")
        failures.append(f"{label}:tradespot-keyboard")
    else:
        missing_spot = sorted(spot_exchanges - set(spot_kb))
        if missing_spot:
            print(f"    [FAIL] {label}: exchanges missing from the /tradespot keyboard: {missing_spot}")
            failures.append(f"{label}:tradespot-keyboard")
        else:
            print(f"    [ok] {label}: /tradespot keyboard offers all {len(spot_kb)} exchanges")
            print(f"        {' '.join(spot_kb)}")

    separation: Dict[str, Any] = RS.verify_trade_and_tradespot_separation(plugin_root, interpreter)
    detail["separation"] = separation
    if separation.get("ok"):
        print(f"    [ok] {label}: /trade and /tradespot are separately registered")
    else:
        print(f"    [FAIL] {label}: /trade and /tradespot separation not proven: {separation}")
        failures.append(f"{label}:trade-tradespot-separation")

    return failures, detail


def run(
    *,
    repo_root: Path,
    hermes_root: Optional[Path] = None,
) -> bool:
    """Run the runtime verification layer.  Returns True when everything holds."""
    print("==> verify effective runtime")
    failures: List[str] = []

    try:
        env = ENV.detect_effective_environment(hermes_root=hermes_root)
    except Exception as exc:  # noqa: BLE001
        print(f"    [FAIL] runtime detection failed: {type(exc).__name__}: {exc}")
        return False

    if env.gateway:
        print(f"    [ok] gateway pid {env.gateway.pid}: {env.gateway.cmdline[:90]}")
    else:
        print("    [note] no running gateway process found")
    print(f"    [ok] effective interpreter: {env.interpreter}")
    if env.venv:
        print(f"    [ok] effective virtualenv: {env.venv}")
    else:
        print("    [note] gateway runs a base interpreter with no virtualenv")
    print(f"    [ok] effective plugins/trade tree: {env.plugin_root}")
    for unit, root in env.web_plugin_roots.items():
        if root is not None:
            print(f"    [ok] {unit} plugins/trade tree: {root}")
        else:
            print(f"    [note] {unit}: no resolvable plugins/trade tree")

    for note in env.notes:
        print(f"    [note] {note}")
    if env.ambiguities:
        for reason in env.ambiguities:
            print(f"    [FAIL] ambiguous environment: {reason}")
        failures.append("ambiguous-environment")
        # An ambiguous environment means the checks below would run against
        # an assumed location. Stop here rather than report a false pass.
        print(f"VERIFY FAILED: {', '.join(failures)}")
        return False

    if env.plugin_root is None or env.interpreter is None:
        print("    [FAIL] effective tree or interpreter is unknown")
        print(f"VERIFY FAILED: {', '.join(failures + ['unknown-environment'])}")
        return False

    # The target tree is the one the operator named, or the live one.
    target_root = env.plugin_root
    live_root = env.plugin_root
    if hermes_root is not None:
        candidate = hermes_root / "plugins" / "trade"
        if candidate.is_dir():
            target_root = candidate

    # --- the tree the gateway imports ------------------------------------
    live_failures, _live_detail = _check_tree("live", live_root, env.interpreter, repo_root)
    failures.extend(live_failures)

    # --- a DIFFERENT target tree (staging / explicit --hermes-root) ------
    if target_root != live_root:
        print(f"    [note] target tree differs from the live tree: {target_root}")
        target_failures, _target_detail = _check_tree(
            "target", target_root, env.interpreter, repo_root
        )
        failures.extend(target_failures)

    # --- 5) gateway restart / stale runtime ------------------------------
    print("==> verify gateway runtime freshness")
    import deploy_runtime as DR

    stale: Dict[str, Any] = DR.gateway_module_ages(live_root)
    state: Dict[str, Any] = DR.gateway_restart_state()
    print(f"    [note] gateway control state: {state.get('state')} pid={state.get('pid')}")
    if stale.get("stale") is True:
        print(
            "    [FAIL] the running gateway started BEFORE the installed tree was written — "
            "it still holds the previous modules"
        )
        failures.append("stale-gateway-runtime")
    elif stale.get("stale") is False:
        print("    [ok] the running gateway started after the installed tree was written")
    else:
        print(f"    [note] {stale.get('reason')}")

    if state.get("restart_requested"):
        print(
            "    [note] a gateway restart is requested but deferred: the gateway drains the "
            "current turn first. Re-run ./verify.sh --trade from a shell outside the "
            "Telegram session to confirm the new pid."
        )

    if failures:
        print(f"VERIFY FAILED: {', '.join(failures)}")
        return False
    print("    [ok] runtime verification passed")
    return True


__all__ = ["run"]
