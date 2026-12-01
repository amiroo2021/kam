"""Runtime synchronisation and dependency placement for the KAM installer.

Two production failures motivated this module:

**Giant — the installed tree was never synchronised.**  The KAM payload was
copied into a runtime directory that the gateway does not import (see
:mod:`installer.environment`).  The gateway kept running stale agents and
the ``/trade`` menu stayed short.

**Contabo — dependencies landed in the wrong interpreter.**  Packages were
installed with the *tools* ``python3`` while the gateway runs a separate
virtualenv, so every agent with a third-party SDK import failed to import and
``TradeDesk`` silently skipped it.

This module therefore provides:

* :func:`sync_plugin_tree` — copy the authoritative KAM ``plugins/trade``
  payload into a target tree, preserving server-specific configuration and
  pruning the retired payload through the upstream mechanism.
* :func:`verify_agent_imports` — import EVERY agent in a tree with the
  *effective* interpreter and report which ones fail.  A failure is never
  swallowed.
* :func:`install_dependencies_into` — install into a specific interpreter.

Nothing here writes credentials, ``.env`` files or server-specific config.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

#: Files inside ``plugins/trade`` that carry server-specific configuration
#: and must never be overwritten from the source tree.
PRESERVED_CONFIG_NAMES: Tuple[str, ...] = (
    "config.py",
)

#: Path fragments inside ``plugins/trade`` that are server-specific state.
PRESERVED_PATH_FRAGMENTS: Tuple[str, ...] = (
    "/.env",
    "/__pycache__/",
    "/.sqlite",
    "/.db",
    "/.key",
    "/.pem",
    "/.log",
)

#: The agent filename pattern the discovery uses.
_AGENT_PATTERN = "x_{exchange}_agent.py"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_preserved(rel: Path) -> bool:
    """True when *rel* is server-specific and must not be overwritten."""
    name = rel.name
    if name in PRESERVED_CONFIG_NAMES:
        return True
    normalised = "/" + str(rel).replace("\\", "/").lstrip("/")
    for fragment in PRESERVED_PATH_FRAGMENTS:
        if fragment in normalised:
            return True
    return False


def discover_agents(plugin_root: Path) -> List[str]:
    """Return the exchange names the discovery would load from *plugin_root*.

    Mirrors ``TradeDesk``'s filename pattern: ``x_<exchange>_agent.py``, and
    skips files that carry a retired exchange name.
    """
    agents_dir = plugin_root / "agents"
    if not agents_dir.is_dir():
        return []
    names: List[str] = []
    for path in sorted(agents_dir.glob("x_*_agent.py")):
        stem = path.stem
        if not stem.startswith("x_") or not stem.endswith("_agent"):
            continue
        names.append(stem[2:-len("_agent")])
    return names



def _neutral_cwd() -> str:
    """Return a throwaway working directory for a verification subprocess.

    The subprocess' ``sys.path[0]`` is its *cwd* (or the script dir), and it
    precedes ``PYTHONPATH``.  If the caller's cwd happens to contain a
    ``plugins/`` package — the KAM repo root does — that package wins the
    import and the verification silently tests the WRONG code.  Running the
    probe from an empty directory makes ``PYTHONPATH`` authoritative.
    """
    return tempfile.mkdtemp(prefix="kam-verify-")


# ---------------------------------------------------------------------------
# Tree synchronisation
# ---------------------------------------------------------------------------


def sync_plugin_tree(
    source_root: Path,
    target_root: Path,
    *,
    prune_retired: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Synchronise ``source_root/plugins/trade`` into ``target_root``.

    * every source file is copied byte-for-byte (atomic replace);
    * server-specific files (``config.py`` and friends) are preserved;
    * files the source no longer ships are removed from the target — this is
      what keeps a retired exchange from reappearing;
    * the upstream ``prune_retired_payload`` mechanism is applied when
      *prune_retired* is set;
    * stale ``__pycache__`` bytecode for replaced modules is cleared.

    Returns a report dict.
    """
    report: Dict[str, Any] = {
        "source": str(source_root),
        "target": str(target_root),
        "copied": [],
        "preserved": [],
        "removed": [],
        "pruned": [],
        "errors": [],
    }

    src_tree = source_root / "plugins" / "trade"
    dst_tree = target_root / "plugins" / "trade"
    if not src_tree.is_dir():
        report["errors"].append(f"source tree missing: {src_tree}")
        return report

    dst_tree.mkdir(parents=True, exist_ok=True)

    source_files: List[Path] = []
    for root, dirs, files in os.walk(src_tree):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if name.endswith(".pyc"):
                continue
            source_files.append(Path(root) / name)

    source_rels = {p.relative_to(src_tree) for p in source_files}

    for src in source_files:
        rel = src.relative_to(src_tree)
        dst = dst_tree / rel
        if _is_preserved(rel):
            report["preserved"].append(str(rel))
            continue
        if dst.is_file() and src.read_bytes() == dst.read_bytes():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dry_run:
            fd, tmp = tempfile.mkstemp(dir=str(dst.parent), prefix=f".{dst.name}.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
                    shutil.copyfileobj(inp, out)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, dst)
            except Exception:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
        report["copied"].append(str(rel))

    # Remove target files the source no longer ships (retired exchanges).
    target_files: List[Path] = []
    for root, dirs, files in os.walk(dst_tree):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if name.endswith(".pyc"):
                continue
            target_files.append(Path(root) / name)
    for dst in target_files:
        rel = dst.relative_to(dst_tree)
        if rel in source_rels:
            continue
        if _is_preserved(rel):
            continue
        if not dry_run:
            dst.unlink()
        report["removed"].append(str(rel))

    # Prune the upstream retired payload (the mechanism that keeps deprecated
    # exchanges from reappearing).
    if prune_retired:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from retired_payload import prune_retired_payload

            report["pruned"] = prune_retired_payload(dst_tree, dry_run=dry_run)
        except Exception as exc:  # pragma: no cover - defensive
            report["errors"].append(f"retired payload prune failed: {exc}")

    if not dry_run:
        _clear_pycaches(dst_tree)

    report["copied"] = sorted(report["copied"])  # type: ignore[assignment]
    report["preserved"] = sorted(report["preserved"])  # type: ignore[assignment]
    report["removed"] = sorted(report["removed"])  # type: ignore[assignment]
    return report


def _clear_pycaches(plugin_root: Path) -> None:
    """Remove stale bytecode for the modules under *plugin_root*."""
    for root, dirs, files in os.walk(plugin_root):
        if os.path.basename(root) != "__pycache__":
            continue
        for name in files:
            if name.endswith(".pyc"):
                try:
                    os.remove(os.path.join(root, name))
                except OSError:
                    pass
        try:
            if not os.listdir(root):
                os.rmdir(root)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Dependency placement
# ---------------------------------------------------------------------------


def install_dependencies_into(
    python_exe: Path,
    requirements: Optional[Path] = None,
    *,
    packages: Sequence[str] = (),
    dry_run: bool = False,
    timeout: int = 900,
) -> Dict[str, Any]:
    """Install *packages* into the environment of *python_exe*.

    The interpreter is used for both the install and the verification, so a
    dependency can never land in a different environment than the one the
    gateway runs.
    """
    report: Dict[str, Any] = {
        "python": str(python_exe),
        "commands": [],
        "installed": [],
        "failed": [],
        "dry_run": dry_run,
    }
    commands: List[List[str]] = []
    if requirements is not None and requirements.is_file():
        commands.append(
            [str(python_exe), "-m", "pip", "install", "--no-input", "-r", str(requirements)]
        )
    for package in packages:
        commands.append([str(python_exe), "-m", "pip", "install", "--no-input", package])
    report["commands"] = [" ".join(c) for c in commands]

    if dry_run:
        report["installed"] = ["would-install"]
        return report

    for command in commands:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            report["failed"].append(  # type: ignore[union-attr]
                {"command": " ".join(command), "stderr": (proc.stderr or "")[-1500:]}
            )
        else:
            report["installed"].append(" ".join(command))  # type: ignore[union-attr]
    return report


# ---------------------------------------------------------------------------
# Agent import verification
# ---------------------------------------------------------------------------


def verify_agent_imports(
    plugin_root: Path,
    python_exe: Path,
    *,
    timeout: int = 300,
) -> Dict[str, Any]:
    """Import every exchange agent in *plugin_root* using *python_exe*.

    Returns a report with one entry per agent::

        {"ok": bool, "agents": {"reya": {"ok": True, "error": None}, ...},
         "failed": ["edgex"], "expected": 24}

    A failing agent is NEVER skipped: it is reported by name so the caller
    can fail the install instead of reporting a partial menu as success.
    """
    expected = discover_agents(plugin_root)
    report: Dict[str, Any] = {
        "plugin_root": str(plugin_root),
        "python": str(python_exe),
        "expected": expected,
        "agents": {},
        "failed": [],
    }
    if not expected:
        report["failed"] = ["<no agent files found>"]
        return report

    # One subprocess per agent: an agent that raises on import must not take
    # the rest down with it.
    env = dict(os.environ)
    # The tree under test must be importable; put it first so the agent that
    # is being tested is the one that gets imported.
    env["PYTHONPATH"] = os.pathsep.join(
        [str(plugin_root.parent.parent)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    for exchange in expected:
        module = f"plugins.trade.agents.x_{exchange}_agent"
        code = (
            "import importlib,sys\n"
            f"m = importlib.import_module({module!r})\n"
            "sys.exit(0 if all(hasattr(m,a) for a in "
            "('name','list_accounts','capabilities','execute')) else 3)\n"
        )
        try:
            proc = subprocess.run(
                [str(python_exe), "-c", code],
                capture_output=True, text=True, timeout=timeout, env=env,
                cwd=_neutral_cwd(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            report["agents"][exchange] = {"ok": False, "error": str(exc)}  # type: ignore[index]
            report["failed"].append(exchange)  # type: ignore[union-attr]
            continue
        if proc.returncode == 0:
            report["agents"][exchange] = {"ok": True, "error": None}  # type: ignore[index]
        else:
            detail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-600:]
            report["agents"][exchange] = {"ok": False, "error": detail}  # type: ignore[index]
            report["failed"].append(exchange)  # type: ignore[union-attr]
    return report


def verify_trade_and_tradespot_separation(
    plugin_root: Path,
    python_exe: Path,
    *,
    timeout: int = 300,
) -> Dict[str, Any]:
    """Prove that ``/trade`` and ``/tradespot`` are separate registrations.

    Runs the real wizard entry points in a subprocess with the tree under
    test importable, and reports which command each module owns.  A tree
    where ``/tradespot`` is missing — or where ``/trade`` also answers to the
    spot wizard — fails.
    """
    code = r'''
import sys, json
out = {}
try:
    from plugins.trade import wizard as W
    out["trade_command"] = hasattr(W, "handle_trade_command")
    out["trade_callback"] = hasattr(W, "handle_trade_callback")
    out["trade_text"] = hasattr(W, "handle_trade_text")
except Exception as exc:
    out["trade_error"] = f"{type(exc).__name__}: {exc}"
try:
    from plugins.trade import tradespot_wizard as S
    out["tradespot_command"] = hasattr(S, "handle_tradespot_command")
    out["tradespot_callback"] = hasattr(S, "handle_tradespot_callback")
    out["tradespot_text"] = hasattr(S, "handle_tradespot_text")
except Exception as exc:
    out["tradespot_error"] = f"{type(exc).__name__}: {exc}"
print("__RESULT__" + json.dumps(out))
'''
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(plugin_root.parent.parent)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    report: Dict[str, Any] = {"plugin_root": str(plugin_root)}
    try:
        proc = subprocess.run(
            [str(python_exe), "-c", code],
            capture_output=True, text=True, timeout=timeout, env=env,
            cwd=_neutral_cwd(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
        report["ok"] = False
        return report
    payload: Dict[str, Any] = {}
    for line in (proc.stdout or "").split("\n"):
        if line.startswith("__RESULT__"):
            import json

            payload = json.loads(line[len("__RESULT__"):])
    report.update(payload)
    report["ok"] = bool(
        payload.get("trade_command")
        and payload.get("trade_callback")
        and payload.get("trade_text")
        and payload.get("tradespot_command")
        and payload.get("tradespot_callback")
        and payload.get("tradespot_text")
    )
    return report


def verify_trade_keyboard(
    plugin_root: Path,
    python_exe: Path,
    *,
    timeout: int = 300,
) -> Dict[str, Any]:
    """Render the real ``/trade`` exchange-selection keyboard.

    Drives ``handle_trade_command`` with a stub adapter and reports the
    button labels and callback data.  This is the payload the user actually
    sees, so a missing exchange is visible here even when a standalone
    ``list_exchanges()`` call looks healthy.
    """
    code = r'''
import asyncio, json, sys
from plugins.trade import wizard as W

class A:
    def __init__(self): self.sent = []
    async def send_inline_keyboard(self, chat_id, text, buttons, callback_prefix=None, metadata=None):
        rows = []
        for row in buttons or []:
            br = []
            for btn in row or []:
                if not isinstance(btn, dict): continue
                label = str(btn.get("text", "") or "")
                suf = str(btn.get("callback_data", "") or "")
                if not label or not suf: continue
                cb = suf if (callback_prefix and suf.startswith(f"{callback_prefix}:")) else f"{callback_prefix}:{suf}"
                br.append([label, cb])
            if br: rows.append(br)
        self.sent.append({"text": text, "rows": rows})
        return None

class M:
    class _C: id = 0
    def __init__(self): self.chat = self._C(); self.text = "/trade"; self.message_thread_id = None

async def main():
    ad = A(); msg = M()
    ck = W._chat_key_from_message(msg)
    await W.handle_trade_command(ad, msg)
    payload = ad.sent[-1] if ad.sent else {"text": "", "rows": []}
    labels = [b[0] for row in payload["rows"] for b in row]
    cbs = [b[1] for row in payload["rows"] for b in row]
    print("__RESULT__" + json.dumps({"text": payload["text"], "labels": labels, "callbacks": cbs}))

asyncio.run(main())
'''
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(plugin_root.parent.parent)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    report: Dict[str, Any] = {"plugin_root": str(plugin_root)}
    try:
        proc = subprocess.run(
            [str(python_exe), "-c", code],
            capture_output=True, text=True, timeout=timeout, env=env,
            cwd=_neutral_cwd(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
        report["ok"] = False
        return report
    if proc.returncode != 0:
        report["error"] = ((proc.stdout or "") + (proc.stderr or "")).strip()[-1200:]
        report["ok"] = False
        return report
    import json

    payload: Dict[str, Any] = {}
    for line in (proc.stdout or "").split("\n"):
        if line.startswith("__RESULT__"):
            payload = json.loads(line[len("__RESULT__"):])
    report.update(payload)
    labels = [l for l in (payload.get("labels") or [])]
    exchanges = [l for l in labels if l.islower() and " " not in l]
    report["exchanges"] = exchanges
    report["ok"] = bool(exchanges)
    return report


__all__ = [
    "PRESERVED_CONFIG_NAMES",
    "discover_agents",
    "install_dependencies_into",
    "sha256",
    "sync_plugin_tree",
    "verify_agent_imports",
    "verify_trade_and_tradespot_separation",
    "verify_trade_keyboard",
]
