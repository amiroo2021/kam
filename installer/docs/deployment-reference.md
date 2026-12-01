# Deployment reference — effective runtime detection

This document is the permanent upstream reference for deploying the KAM trade
plugin.  It records two real production failures, the layouts the installer
supports, and the procedures that prevent them from recurring.

## The two failures

### Giant — import-path shadowing

**Symptom.**  The KAM tree was synchronised into a runtime directory, the
repository was byte-identical to the deployed payload, `TradeDesk
.list_exchanges()` reported every exchange — and the Telegram `/trade` menu
still did not offer the new exchange.

**Cause.**  Hermes' gateway entry points both insert the Hermes *install root*
at `sys.path[0]`:

- `hermes_cli/main.py` — `sys.path.insert(0, _bootstrap_root)`
- `gateway/run.py` — `sys.path.insert(0, str(Path(__file__).parent.parent))`

Python resolves `plugins.trade` against `sys.path` **in order**, so the
install root wins even though `PYTHONPATH` points somewhere else.  The
gateway therefore imported `/usr/local/lib/hermes-agent/plugins/trade`, while
the deploy had written to `.../runtimes/hermes-gateway-src/plugins/trade`.

The runtime tree was shadowed.  It was correct, current, and irrelevant.

**Why the obvious check did not catch it.**  A probe that imports
`plugins.trade` in a plain interpreter resolves by *that* interpreter's
`sys.path`.  In a clean shell it found the freshly synced tree and reported a
healthy exchange list.  Only resolving the module the way the *gateway*
resolves it reveals the shadowing.

**Prevention.**  `installer/environment.py` resolves
`plugins.trade.wizard` against the gateway's own candidate roots, in the
gateway's own order, and reports the tree that actually wins.  The deploy
writes to every tree the live surfaces import, not to one chosen path.

### Contabo — Python environment mismatch

**Symptom.**  The install reported success.  Several exchange agents were
absent from the `/trade` menu, with no error logged anywhere.

**Cause.**  Dependencies were installed with the *tools* interpreter (a shell
`python3`) while the gateway runs a separate virtualenv.  Every agent with a
third-party SDK import (`edgex_sdk`, `hyperliquid`, `lighter`, `apexomni`, …)
raised `ImportError` on import, and `TradeDesk._iter_agent_files()` **silently
skips** an agent that fails to import.  The payload was present; the code was
unloadable.

**Prevention.**  `installer/environment.py` resolves the interpreter the
gateway runs, and `installer/runtime_sync.py` installs into that interpreter
and then imports every agent with it.  A failing import is reported **by
name** — never skipped, never summarised away.

**Subtlety that makes this harder to detect.**  A virtualenv's
`bin/python` is a *symlink* to the base interpreter.  `/proc/<pid>/exe`
resolves that symlink and reports the **base** interpreter, which has a
different `site-packages`.  The virtualenv is recoverable only from the
process's `argv[0]` — the interpreter path *as invoked* — or from the
service unit's `ExecStart`.  The installer uses `argv[0]` first and treats
`/proc/<pid>/exe` as a cross-check.

## Supported installation layouts

The installer detects the layout; it never assumes one.

| Layout | Install tree | Gateway interpreter | Plugin tree |
|---|---|---|---|
| **Traditional** | `/usr/local/lib/hermes-agent` | `<install-root>/venv/bin/python` | `<install-root>/plugins/trade` |
| **Managed, separate venv** (Contabo) | `/usr/local/lib/hermes-agent` | a virtualenv *outside* the install tree | `<install-root>/plugins/trade` |
| **Shadowed runtime** (Giant) | `/usr/local/lib/hermes-agent` | `<install-root>/venv/bin/python` | `<install-root>/plugins/trade` — **not** the `PYTHONPATH` tree |
| **Drop-in runtime tree** | any root a systemd drop-in points at | per the unit's `ExecStart` | per the unit's `WorkingDirectory`/`PYTHONPATH` |

The gateway service is found in the **system** scope first, then the **user**
scope.  The states are kept distinct rather than collapsed:

| Property | Question it answers |
|---|---|
| `LoadState` | Is the unit *installed*? (`loaded` vs `not-found`) |
| `ActiveState` | Is it *running*? (`active` / `inactive` / `failed`) |
| `MainPID` | Which process serves it? |
| `ExecStart` | Which interpreter does it use? |
| `WorkingDirectory` | Which tree does it run from? |
| `FragmentPath` | Where is the unit file? (proves installation) |

A unit that is **installed but inactive** is still a valid deployment target —
`LoadState=loaded` with a `FragmentPath` proves the installation exists even
when `ActiveState != active`.  The installer treats the two states as
independent.

## Dependency installation and verification

```bash
# Install into the environment the GATEWAY runs, then verify by import.
./install.sh --trade --hermes-root /usr/local/lib/hermes-agent
```

The installer:

1. detects the effective interpreter and virtualenv;
2. installs `installer/requirements.txt` and the SDK manifest
   (`installer/sdk_dependencies.json`) **into that interpreter**;
3. imports **every** `x_<exchange>_agent.py` with that interpreter;
4. reports each failure by name.

The verification probes run from a throwaway empty directory.  This matters:
a probe's `sys.path[0]` is its working directory, and a working directory
that contains a `plugins/` package (the KAM repository root does) wins the
import and silently tests the wrong code.

```bash
# Verify an agent imports at all
<gateway-interpreter> -c "import plugins.trade.agents.x_reya_agent"
```

## Runtime synchronisation

The payload's authoritative source is the repository.  The installer
synchronises it into every tree the live surfaces import:

- the tree the gateway imports;
- the tree `webtrade.service` imports;
- the tree `webtrade2.service` imports.

Per tree:

- every source file is copied byte-for-byte (atomic replace);
- **server-specific files are preserved** — `config.py` and anything under a
  `.env`/`.db`/`.key`/`.pem` path;
- files the source no longer ships are **removed** from the target;
- the upstream retired-payload mechanism (`installer/retired_payload.py`)
  prunes retired exchanges, so a deprecated venue cannot reappear;
- stale `__pycache__` bytecode for replaced modules is cleared.

Nothing in the sync touches `.env`, credentials, wallet files, account
mappings or systemd units.

## Gateway restart

The gateway must be restarted for a synchronised payload to take effect: the
running process holds the previous modules in `sys.modules`.

**From inside the gateway** (i.e. an install started from a Telegram
session), `systemctl restart` and `hermes gateway restart` are blocked by
Hermes' own lifecycle guard — SIGTERM would kill the command mid-flight.  The
permitted in-band route is the unit's `ExecReload`:

```bash
XDG_RUNTIME_DIR=/run/user/0 systemctl --user reload hermes-gateway.service
```

That queues an in-band restart which **drains the current turn first**, so the
new PID appears only after the turn ends.  This is safe from a Telegram
session: the restart lands *after* the reply, not during it.  The installer
reports the outcome as **deferred**, not as a failure.

**From a shell outside the gateway**, a normal restart is fine:

```bash
hermes gateway restart
```

Confirm the new PID:

```bash
XDG_RUNTIME_DIR=/run/user/0 systemctl --user show hermes-gateway.service -p MainPID
```

A gateway that started **before** the payload was written still holds the old
bytecode.  `installer/verify_runtime.py` compares the process start time with
the newest installed file and fails when the gateway is stale.

## Verifying a deployment

```bash
./verify.sh --trade
```

The runtime layer checks:

| Check | Fails when |
|---|---|
| Effective runtime detection | the tree or interpreter cannot be determined |
| Repository/runtime consistency | the installed tree differs from the committed source |
| Exchange agent imports | any agent fails to import |
| `/trade` keyboard | an exchange has no button in the rendered keyboard |
| `/trade` vs `/tradespot` | the two commands are not separately registered |
| Gateway freshness | the running gateway predates the installed payload |

The verification renders the **real** keyboard through
`handle_trade_command` and the adapter's own keyboard builder, so the button
list is what the user actually sees — not a `list_exchanges()` call in a
different interpreter.

## Troubleshooting a missing exchange agent

Work down this list; each step is read-only.

```bash
# 1. Which tree does the GATEWAY import? (not which tree looks right)
python - <<'PY'
import sys; sys.path.insert(0, "/usr/local/lib/hermes-agent")
import importlib.util as u
print(u.find_spec("plugins.trade.wizard").origin)
PY

# 2. Does the agent file exist in THAT tree?
ls "<resolved-tree>/agents/x_<exchange>_agent.py"

# 3. Does it import with the GATEWAY's interpreter?
tr '\0' '\n' < /proc/$(pgrep -f 'hermes_cli.main gateway run' | head -1)/environ | grep -E '^(VIRTUAL_ENV|PYTHONPATH)='
<gateway-interpreter> -c "import plugins.trade.agents.x_<exchange>_agent"

# 4. Is it in the retired denylist?
grep -n "_RETIRED_EXCHANGE_NAMES" -A 8 "<resolved-tree>/tradedesk.py"

# 5. Did the gateway restart AFTER the payload was written?
XDG_RUNTIME_DIR=/run/user/0 systemctl --user show hermes-gateway.service -p MainPID -p ExecMainStartTimestamp
```

Common causes, in the order they occur:

1. **Shadowed tree** — the payload is in the tree the gateway does not
   import.  Symptom: the file exists, the repository matches, the menu is
   short.  Fix: deploy into the *effective* tree.
2. **Wrong interpreter** — the dependency is installed for a different
   Python.  Symptom: `ImportError: No module named 'edgex_sdk'` in the
   agent's import.  Fix: install into the gateway's virtualenv.
3. **Stale gateway** — the payload is current but the process predates it.
   Symptom: the menu is short even though every file matches.  Fix: restart.
4. **Retired venue** — the agent is deliberately not discovered.  Symptom: no
   import error, no button.  Fix: it is retired; do not restore it.
5. **Deferred restart** — the restart was queued but the turn has not ended.
   Symptom: everything on disk is correct, the menu is unchanged.  Fix: wait
   for the turn to end, then re-verify.

## See also

- `installer/environment.py` — effective runtime detection.
- `installer/runtime_sync.py` — tree synchronisation, dependency placement,
  import verification.
- `installer/deploy_runtime.py` — the deploy orchestrator and the deferred
  gateway restart.
- `installer/verify_runtime.py` — the runtime verification layer.
- `installer/tests/test_effective_environment.py` — the regression tests for
  both production failures.
