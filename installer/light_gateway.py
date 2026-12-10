"""Plan a native plugin for one existing Hermes profile. No service or host source writes."""

import json
import os
import subprocess
from pathlib import Path

from .light_plugin.compat import source as adapter_source


def shared_paths(ctx):
    return (ctx.hermes_home / "config.yaml",)


def _read(ctx):
    (path,) = shared_paths(ctx)
    import stat

    import yaml

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raw = b""
    else:
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("profile config is not a regular file")
            raw = stream.read()
    obj = yaml.safe_load(raw) if raw.strip() else {}
    if not isinstance(obj, dict) or not isinstance(obj.get("plugins", {}), dict):
        raise ValueError("invalid Hermes plugin config")
    for k in ("enabled", "disabled"):
        v = obj.get("plugins", {}).get(k, [])
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ValueError("invalid Hermes plugin selections")
    return raw, obj


def snapshot(ctx):
    _, obj = _read(ctx)
    state = {
        "section": "plugins" in obj,
        "lists": {k: v for k, v in obj.get("plugins", {}).items() if k in ("enabled", "disabled")},
    }
    if "enabled" not in state["lists"]:
        state["default_enabled"] = json.loads(
            _host(
                ctx,
                "import json;from hermes_cli.plugins_cmd import _get_enabled_set;print(json.dumps(sorted(_get_enabled_set())))",
            )
        )
    return state


def _host(ctx, script, *args):
    env = dict(
        PATH=os.defpath,
        HOME=str(ctx.hermes_home),
        HERMES_HOME=str(ctx.hermes_home),
        PYTHONDONTWRITEBYTECODE="1",
    )
    return subprocess.check_output(
        [
            str(ctx.gateway_python),
            "-IB",
            "-c",
            "import sys;sys.path.insert(0,sys.argv[1]);" + script,
            str(ctx.hermes_root),
            *map(str, args),
        ],
        env=env,
        cwd=ctx.hermes_root,
        timeout=30,
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()


def _edit(ctx, *, remove=None):
    raw, obj = _read(ctx)
    slug = ctx.product + "-gateway"
    prior = snapshot(ctx)
    section = dict(obj.get("plugins", {}))
    if remove is None:
        enabled = section.get("enabled")
        if enabled is None:
            enabled = prior["default_enabled"]
        section["enabled"] = enabled if slug in enabled else [*enabled, slug]
        if slug in section.get("disabled", []):
            section["disabled"] = [s for s in section["disabled"] if s != slug]
    else:
        for key in ("enabled", "disabled"):
            current = [s for s in section.get(key, []) if s != slug]
            old = remove["lists"].get(key, [])
            if slug in old:
                current.insert(min(old.index(slug), len(current)), slug)
            if (
                key == "enabled"
                and key not in remove["lists"]
                and current == remove.get("default_enabled", [])
            ):
                current = []
            if key in remove["lists"] or current:
                section[key] = current
            else:
                section.pop(key, None)
    if not section and remove and not remove["section"]:
        obj.pop("plugins", None)
    else:
        obj["plugins"] = section
    if prior == {
        "section": "plugins" in obj,
        "lists": {k: v for k, v in section.items() if k in ("enabled", "disabled")},
    }:
        return raw
    return _config_bytes(raw, obj)


def _config_bytes(raw, target):
    """Edit only the selection nodes. Refuse ambiguous/aliased YAML rather than rewrite it."""
    import yaml

    text = raw.decode()
    nl = "\r\n" if "\r\n" in text else "\n"
    current = yaml.safe_load(text) or {}

    def entries(node):
        out = {k.value: (k, v) for k, v in node.value}
        if len(out) != len(node.value):
            raise ValueError("ambiguous duplicate configuration key")
        return out

    def line_start(at):
        return text.rfind("\n", 0, at) + 1

    def after(at):
        i = text.find("\n", at)
        return len(text) if i < 0 else i + 1

    def edit(parent, key, value, delete=False):
        nonlocal text
        fields = entries(parent)
        pair = fields.get(key)
        a = b = 0
        sub = ""
        if not pair:
            if parent.flow_style:
                a = b = parent.end_mark.index - 1
                sub = (", " if fields else "") + key + ": " + json.dumps(value)
            else:
                a = b = parent.value[0][0].start_mark.index
                sub = key + ": " + json.dumps(value) + nl + " " * parent.value[0][0].start_mark.column
        else:
            k, node = pair
            if delete:
                if parent.flow_style:
                    pairs = list(fields.values())
                    ix = pairs.index(pair)
                    a = k.start_mark.index if ix == 0 else pairs[ix - 1][1].end_mark.index
                    b = (
                        pairs[ix + 1][0].start_mark.index
                        if ix == 0 and len(pairs) > 1
                        else node.end_mark.index
                    )
                else:
                    a = line_start(k.start_mark.index)
                    last = node
                    while last.id in ("sequence", "mapping") and not last.flow_style and last.value:
                        last = last.value[-1] if last.id == "sequence" else last.value[-1][1]
                    b = after(last.end_mark.index)
            elif node.flow_style:
                a, b = node.start_mark.index, node.end_mark.index
                if "\n" in text[a:b] and "#" in text[a:b]:
                    raise ValueError("ambiguous commented flow-style plugin list")
                sub = json.dumps(value, ensure_ascii=False)
            else:
                # Keep unmodified lines/comments and edit just this block list.
                rows = node.value
                old = [n.value for n in rows]
                if len(value) == len(old) + 1:
                    idx = next((i for i in range(len(value)) if value[:i] + value[i + 1 :] == old), None)
                    if idx is None:
                        raise ValueError("non-additive config edit")
                    a = b = (
                        line_start(rows[idx].start_mark.index)
                        if idx < len(rows)
                        else after(rows[-1].end_mark.index)
                    )
                    indent = node.start_mark.column
                    sub = (
                        ("" if a == 0 or text[a - 1] == "\n" else nl)
                        + " " * indent
                        + "- "
                        + json.dumps(value[idx])
                        + nl
                    )
                elif value:
                    for n in reversed(rows):
                        if n.value not in value:
                            a, b = line_start(n.start_mark.index), after(n.end_mark.index)
                            text = text[:a] + text[b:]
                    return
                else:
                    a, b = node.start_mark.index, rows[-1].end_mark.index
                    sub = "[]"
        text = text[:a] + sub + text[b:]

    root = yaml.compose(text)
    if root is None:
        text += ("" if not text or text.endswith("\n") else nl) + yaml.safe_dump(target, sort_keys=False)
    elif ("plugins" in current) != ("plugins" in target):
        edit(root, "plugins", target.get("plugins"), delete="plugins" not in target)
    else:
        for key in ("enabled", "disabled"):
            old = current["plugins"]
            new = target["plugins"]
            if (key in old) != (key in new) or old.get(key) != new.get(key):
                edit(entries(yaml.compose(text))["plugins"][1], key, new.get(key), delete=key not in new)
    if (yaml.safe_load(text) or {}) != target:
        raise ValueError("could not preserve unrelated Hermes config")
    return text.encode()


def remove_selection(ctx, before):
    """Return config bytes, restoring only this slug without discarding later edits."""
    return _edit(ctx, remove=before)


def _payload(ctx):
    slug = ctx.product + "-gateway"
    dest = ctx.hermes_home / "plugins" / slug
    source = ctx.source / "installer/light_plugin"
    files = {
        dest / name: (source / name).read_bytes()
        for name in (
            "__init__.py",
            "bridge.py",
            "engine.py",
            "rpc.py",
            "composition.py",
            "routes.py",
            "compat.py",
        )
    }
    files[dest / "plugin.yaml"] = (
        f"name: {slug}\nversion: 1.0.0\ndescription: Native {ctx.product} Telegram desks\nhooks: []\n".encode()
    )
    binding = dict(
        product=ctx.product,
        source=str(ctx.source),
        venv=str(ctx.venv),
        worker=str(ctx.worker_venv),
        host=str(ctx.hermes_root),
        home=str(ctx.hermes_home),
        revision=ctx.revision,
    )
    files[dest / "binding.json"] = json.dumps(binding, sort_keys=True).encode()
    return files


def preflight(ctx):
    # Run only the shipped stdlib probe with the serving interpreter. No release,
    # config parse, product environment or installed plugin is needed at this stage.
    result = _host(
        ctx,
        """
import _xxsubinterpreters, runpy
from pathlib import Path
if sys.implementation.name!='cpython' or sys.version_info[:2]!=(3,11):raise RuntimeError('incompatible gateway Python ABI')
from hermes_cli.plugins import PluginContext
from telegram.ext import Application,CommandHandler,CallbackQueryHandler,MessageHandler
probe=runpy.run_path(sys.argv[2])
try: print(probe['detect'](Path(sys.argv[1]), PluginContext)[0])
except RuntimeError as exc: print('unsupported: '+str(exc))
""",
        Path(__file__).with_name("light_plugin") / "compat.py",
    )
    if result not in ("native", "anchored"):
        raise RuntimeError("Telegram registration preflight: " + result)
    return result


def _plan(ctx):
    return {**_payload(ctx), shared_paths(ctx)[0]: _edit(ctx)}


def plan(ctx):
    preflight(ctx)
    return _plan(ctx)


def verify(ctx):
    slug = ctx.product + "-gateway"
    pkg = ctx.hermes_home / "plugins" / slug
    mode = preflight(ctx)
    for path, expected in _plan(ctx).items():
        if path.is_symlink() or path.read_bytes() != expected:
            raise ValueError("native plugin drift: " + str(path))
    # Stock manifest admission AND real PluginContext registration in a fresh interpreter;
    # this pre-restart check is deliberately not a claim about the running PTB app.
    _host(
        ctx,
        """
from pathlib import Path
from hermes_cli.plugins import get_plugin_manager
from hermes_cli.plugins_cmd import _get_enabled_set, _get_disabled_set
p=Path(sys.argv[2]); manager=get_plugin_manager()
if p.name not in _get_enabled_set() or p.name in _get_disabled_set():raise RuntimeError('plugin not selected')
try:
    from hermes_cli.plugins_manifest import parse_manifest_file as parse
except ModuleNotFoundError as exc:
    if exc.name != 'hermes_cli.plugins_manifest':raise
    parse=manager._parse_manifest
else:
    from hermes_cli.plugins_discovery import gate_manifest
    if gate_manifest(parse(p/'plugin.yaml',p,'user',''),_get_disabled_set(),_get_enabled_set()).action!='load':raise RuntimeError('plugin not admitted')
m=parse(p/'plugin.yaml',p,'user','')
if sys.argv[3]=='anchored':
    platform=Path(sys.argv[1])/'plugins/platforms/telegram'
    manager._load_plugin(parse(platform/'plugin.yaml', platform,'bundled',''))
manager._load_plugin(m)
if sys.argv[3]=='native':
    (factory,)=[f for f,n in manager.get_telegram_handler_factories() if n==p.name]
else:
    loaded=manager._plugins[p.name]
    if not loaded.enabled or loaded.error:raise RuntimeError('plugin not admitted')
    cls=loaded.module.compat.serving_class(sys.argv[1]);factory=cls._bot.bind
if Path(factory.__code__.co_filename).resolve()!=p/'__init__.py':raise RuntimeError('wrong registered plugin origin')
""",
        pkg,
        mode,
    )


def verify_running(ctx, pid):
    for path, expected in _payload(ctx).items():
        if path.is_symlink() or path.read_bytes() != expected:
            raise RuntimeError("serving plugin differs from release")
    _receipt(ctx, pid, "json")


def _receipt(ctx, pid, suffix):
    pkg = ctx.hermes_home / "plugins" / (ctx.product + "-gateway")
    receipt = pkg.parent.parent / "cache" / (ctx.product + "-gateway." + suffix)
    import hashlib

    digest = hashlib.sha256(adapter_source(ctx.hermes_root).read_bytes()).hexdigest()
    data = json.loads(receipt.read_bytes())
    generation = Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()[19]
    if data != dict(
        pid=int(pid),
        adapter_sha256=digest,
        generation=generation,
        boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        binding=json.loads((pkg / "binding.json").read_bytes()),
        routes=["trade", "tradespot", "callback", "active-text"],
    ):
        raise RuntimeError("current gateway has not mounted the selected product")
