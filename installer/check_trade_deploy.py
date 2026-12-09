#!/usr/bin/env python3
"""Read-only check that deployed /trade files match a git commit.

Discovers runtime trees from running service configuration and process
environments. Prints a report. Never copies files, edits configuration,
restarts services, or places orders.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

TRADE_PREFIX = "plugins/trade/"
SECRET_PARTS = (".env", "credential", "secret", "private", "journal", "cache")
DEFAULT_SERVICES = (
    ("hermes-gateway.service", True),
    ("webtrade.service", False),
    ("webtrade2.service", False),
)


def split_commits(latest: str, expected: Optional[Mapping[str, str]]) -> Dict[str, Any]:
    """Keep the latest GitHub commit separate from a recorded deploy commit."""
    return {
        "latest_github": latest,
        "expected_deployed": dict(expected) if expected else "unknown",
    }


def module_evidence(
    *,
    configured_root: str,
    reconstructed: Mapping[str, str],
    observed: Optional[Mapping[str, str]],
) -> Dict[str, Any]:
    """A file on disk is not evidence that a process loaded it."""
    return {
        "configured_root": configured_root,
        "reconstructed": dict(reconstructed),
        "observed": dict(observed) if observed else "unknown",
        "loaded": sorted(observed) if observed else [],
    }


def reconstruct_trade_origin(root: str, fullname: str) -> Optional[str]:
    rel = Path(*fullname.split(".")).with_suffix(".py")
    path = Path(root) / rel
    if path.is_file():
        return str(path)
    init = Path(root) / Path(*fullname.split(".")) / "__init__.py"
    return str(init) if init.is_file() else None


def gateway_import_root(*, configured: str, execstart: str, install_root: str) -> str:
    """The gateway loads the install tree unless the trade pin is on ExecStart."""
    if "pin_trade_src" in (execstart or ""):
        return configured
    return install_root


def runtime_root_from_environ(environ: Mapping[str, str]) -> Optional[str]:
    """Pick the configured source root. This is not proof of the loaded module."""
    src = str(environ.get("HERMES_PYTHON_SRC_ROOT") or "").strip()
    if src:
        return src.rstrip("/")
    bundled = str(environ.get("HERMES_BUNDLED_PLUGINS") or "").strip()
    if bundled.endswith("/plugins"):
        return bundled[: -len("/plugins")].rstrip("/")
    pythonpath = str(environ.get("PYTHONPATH") or "").strip()
    if not pythonpath:
        return None
    first = pythonpath.split(os.pathsep)[0].strip()
    return first.rstrip("/") or None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_trade_source(rel: str) -> bool:
    if not rel.startswith(TRADE_PREFIX) or not rel.endswith(".py"):
        return False
    if "/tests/" in rel or rel.startswith(TRADE_PREFIX + "tests/"):
        return False
    if "/__pycache__/" in rel or rel.endswith(".pyc"):
        return False
    lowered = rel.lower()
    return not any(part in lowered for part in SECRET_PARTS)


def _secret_path(rel: str) -> bool:
    lowered = rel.lower()
    name = Path(rel).name.lower()
    return name == ".env" or name.startswith(".env.") or any(part in lowered for part in SECRET_PARTS)


def compare_trees(
    *,
    services: Sequence[Mapping[str, Any]],
    blobs: Mapping[str, bytes],
    overrides: Sequence[Mapping[str, str]],
) -> Dict[str, Any]:
    """Compare discovered runtime trees with commit blobs. Read-only."""
    expected = {rel: _sha256(data) for rel, data in blobs.items() if _is_trade_source(rel)}
    override_reasons = {item["path"]: item.get("reason", "") for item in overrides}
    missing: List[Dict[str, str]] = []
    modified: List[Dict[str, str]] = []
    unexpected: List[Dict[str, str]] = []
    overrides_hit: List[Dict[str, str]] = []
    restart_pending: List[Dict[str, Any]] = []
    hashes_by_path: Dict[str, Dict[str, str]] = {}

    for service in services:
        name = str(service["name"])
        root = Path(str(service["runtime_root"]))
        started = int(service.get("started_epoch") or 0)
        pid = service.get("pid")
        unit_root = str(service.get("unit_runtime_root") or "")
        if unit_root and unit_root.rstrip("/") != str(root).rstrip("/"):
            restart_pending.append({
                "service": name,
                "pid": pid,
                "path": "",
                "reason": "unit environment runtime root differs from the running process",
            })
        seen = set()
        trade_root = root / "plugins" / "trade"
        if trade_root.is_dir():
            for path in trade_root.rglob("*.py"):
                if "__pycache__" in path.parts:
                    continue
                rel = path.relative_to(root).as_posix()
                if _secret_path(rel) or not _is_trade_source(rel):
                    continue
                seen.add(rel)
                actual = _sha256(path.read_bytes())
                hashes_by_path.setdefault(rel, {})[name] = actual
                if rel not in expected:
                    unexpected.append({"service": name, "path": rel})
                    continue
                if actual != expected[rel]:
                    if rel in override_reasons:
                        overrides_hit.append({
                            "service": name,
                            "path": rel,
                            "reason": override_reasons[rel],
                        })
                    else:
                        modified.append({
                            "service": name,
                            "path": rel,
                            "expected_sha256": expected[rel],
                            "actual_sha256": actual,
                        })
                if started and path.stat().st_mtime > started:
                    restart_pending.append({
                        "service": name,
                        "pid": pid,
                        "path": rel,
                        "reason": "file mtime is newer than process start",
                    })
        for rel in sorted(expected):
            if rel not in seen:
                missing.append({"service": name, "path": rel})

    tree_differences = []
    for rel, by_service in sorted(hashes_by_path.items()):
        if len(set(by_service.values())) > 1:
            tree_differences.append({"path": rel, "services": sorted(by_service)})

    github_not_deployed = [
        {"service": item["service"], "path": item["path"], "kind": "missing"}
        for item in missing
    ] + [
        {"service": item["service"], "path": item["path"], "kind": "modified"}
        for item in modified
    ]
    ok = not any((missing, modified, unexpected, tree_differences, restart_pending))
    return {
        "ok": ok,
        "missing": missing,
        "modified": modified,
        "unexpected": unexpected,
        "tree_differences": tree_differences,
        "github_not_deployed": github_not_deployed,
        "restart_pending": restart_pending,
        "overrides": overrides_hit,
    }


def render_text(report: Mapping[str, Any]) -> str:
    lines = ["Trade deploy check: " + ("clean" if report.get("ok") else "findings")]
    for key in (
        "missing",
        "modified",
        "unexpected",
        "tree_differences",
        "github_not_deployed",
        "restart_pending",
        "overrides",
    ):
        rows = report.get(key) or []
        lines.append(f"{key}: {len(rows)}")
        for row in rows:
            if key == "modified":
                lines.append(
                    f"  {row['service']} {row['path']} expected {row['expected_sha256'][:12]} actual {row['actual_sha256'][:12]}"
                )
            elif key == "tree_differences":
                lines.append(f"  {row['path']} services {', '.join(row['services'])}")
            elif key == "overrides":
                lines.append(f"  {row['service']} {row['path']} ({row['reason']})")
            elif key == "restart_pending":
                lines.append(f"  {row['service']} pid {row.get('pid')} {row.get('path') or row.get('reason')}")
            else:
                lines.append(f"  {row.get('service', '')} {row.get('path', '')} {row.get('kind', '')}".rstrip())
    return "\n".join(lines)


def _parse_environment(raw: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in raw.split():
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        out[key] = value
    return out


def _proc_environ(pid: int) -> Dict[str, str]:
    data = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    out: Dict[str, str] = {}
    for item in data:
        if b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        out[key.decode(errors="replace")] = value.decode(errors="replace")
    return out


def _process_start_epoch(pid: int) -> int:
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    # comm can contain spaces and parentheses; starttime is the 22nd field
    # after the closing parenthesis of comm.
    end = stat.rfind(")")
    fields = stat[end + 2 :].split()
    start_ticks = int(fields[19])
    clk = os.sysconf("SC_CLK_TCK")
    btime = 0
    for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
        if line.startswith("btime "):
            btime = int(line.split()[1])
            break
    return btime + start_ticks // clk


def discover_services(names: Iterable[tuple] = DEFAULT_SERVICES) -> List[Dict[str, Any]]:
    found = []
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/0")
    for name, user in names:
        cmd = ["systemctl"]
        if user:
            cmd.append("--user")
        cmd += ["show", name, "-p", "MainPID", "-p", "ActiveState", "-p", "Environment", "-p", "ExecStart"]
        labeled = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=env)
        if labeled.returncode != 0:
            found.append({
                "name": name,
                "error": "systemctl show failed",
                "runtime_root": "",
                "unit_runtime_root": "",
                "pid": None,
                "started_epoch": 0,
            })
            continue
        props: Dict[str, str] = {}
        for line in labeled.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                props[key] = value
        pid_text = props.get("MainPID") or "0"
        pid = int(pid_text) if pid_text.isdigit() else 0
        unit_env = _parse_environment(props.get("Environment") or "")
        unit_root = runtime_root_from_environ(unit_env) or ""
        process_env = _proc_environ(pid) if pid else {}
        root = runtime_root_from_environ(process_env) or unit_root
        started = _process_start_epoch(pid) if pid else 0
        found.append({
            "name": name,
            "pid": pid or None,
            "active": props.get("ActiveState"),
            "runtime_root": root,
            "unit_runtime_root": unit_root or root,
            "started_epoch": started,
            "execstart": props.get("ExecStart") or "",
        })
    return found


def load_blobs(repo: Path, commit: str) -> Dict[str, bytes]:
    listing = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", commit, "plugins/trade"],
        capture_output=True, timeout=60,
    )
    if listing.returncode != 0:
        raise RuntimeError(listing.stderr.decode(errors="replace")[-300:])
    blobs = {}
    for rel in listing.stdout.decode().splitlines():
        if not _is_trade_source(rel):
            continue
        show = subprocess.run(
            ["git", "-C", str(repo), "show", f"{commit}:{rel}"],
            capture_output=True, timeout=60,
        )
        if show.returncode != 0:
            continue
        blobs[rel] = show.stdout
    return blobs


def load_overrides(path: Path) -> List[Dict[str, str]]:
    if not path.is_file():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    return list(payload.get("overrides") or [])


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only /trade deploy consistency check")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--commit", default="origin/main", help="blob comparison commit; not the deployed commit")
    parser.add_argument("--repo", default="")
    parser.add_argument("--overrides", default="")
    parser.add_argument("--expected-file", default="/root/.config/hermes/trade-deploy-expected.json")
    args = parser.parse_args(argv)
    repo = Path(args.repo) if args.repo else Path(__file__).resolve().parents[1]
    latest = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "origin/main"], text=True, timeout=30,
    ).strip()
    comparison = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", args.commit], text=True, timeout=30,
    ).strip()
    expected = None
    expected_path = Path(args.expected_file)
    if expected_path.is_file():
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
    overrides_path = Path(args.overrides) if args.overrides else repo / "installer" / "trade_deploy_overrides.json"
    services = discover_services()
    report = compare_trees(
        services=services,
        blobs=load_blobs(repo, comparison),
        overrides=load_overrides(overrides_path),
    )
    report.update(split_commits(latest, expected))
    report["comparison_commit"] = comparison
    report["commit"] = comparison
    report["services"] = []
    for service in services:
        configured = str(service.get("runtime_root") or "")
        execstart = str(service.get("execstart") or "")
        root = configured
        if service.get("name") == "hermes-gateway.service":
            install_root = "/usr/local/lib/hermes-agent"
            marker = "/venv/bin/python"
            if marker in execstart:
                install_root = execstart.split(marker, 1)[0].rsplit("=", 1)[-1]
            root = gateway_import_root(
                configured=configured,
                execstart=execstart,
                install_root=install_root,
            )
        names = (
            "plugins.trade.wizard",
            "plugins.trade.agents.nado_rate_limit",
            "plugins.trade.progress_dispatcher",
        )
        reconstructed = {
            name: reconstruct_trade_origin(root, name)
            for name in names
            if root
        }
        evidence = module_evidence(
            configured_root=configured,
            reconstructed={k: v for k, v in reconstructed.items() if v},
            observed=None,
        )
        evidence["import_root"] = root
        evidence["mixed_tree"] = bool(configured and root and configured != root)
        report["services"].append({"name": service.get("name"), "pid": service.get("pid"), **evidence})
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_text(report))
        print(f"latest_github: {report['latest_github']}")
        print(f"expected_deployed: {report['expected_deployed']}")
        print(f"comparison_commit: {comparison}")
        print("loaded modules: unknown (file hashes are not process evidence)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
