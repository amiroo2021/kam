"""Scratch-only, no-polling exercise of the stock Hermes + native PTB application.

Usage: HERMES_TEST_ROOT=... LIGHT_TEST_PREFIX=... python test_light_ptb.py
Run under an unprivileged fixture or private mount/network namespaces for UniTrade.
"""

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = json.loads((ROOT / "RELEASE.json").read_text())["product"]


from itertools import count

_update_ids = count(1)


def update(app, desk, slot, user=7):
    from telegram import Update

    actor = dict(id=user, first_name="person", is_bot=False)
    chat = {"trade": 100, "tradespot": 101}.get(desk, 102)
    text = {"command": "/" + desk, "callback": desk + ":home", "text": "not-a-number"}[slot]
    msg = dict(chat=dict(id=chat, type="private"), date=123, message_id=1, text=text)
    msg["from"] = actor
    if slot == "command":
        msg["entities"] = [dict(type="bot_command", offset=0, length=len(text))]
    if slot == "callback":
        msg["from"] = dict(id=7 if user == 8 else 1, first_name="keyboard author", is_bot=user != 8)
        body = dict(callback_query=dict(id="test", chat_instance="x", message=msg, data=text))
        body["callback_query"]["from"] = actor
    else:
        body = dict(message=msg)
    return Update.de_json(dict(update_id=next(_update_ids), **body), app.bot)


async def exercise(work):
    host = Path(os.environ["HERMES_TEST_ROOT"]).resolve()
    prefix = Path(os.environ["LIGHT_TEST_PREFIX"]).resolve()
    home = work / "profile"
    home.mkdir()
    os.environ.update(HOME=str(home), HERMES_HOME=str(home))
    stock = work / "stock"
    stock.mkdir()
    # Test stock tracked adapter, never the locally deployed file with optional patches.
    raw = subprocess.check_output(["git", "-C", host, "archive", "HEAD"])
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        tar.extractall(stock, filter="data")
    sys.path.insert(0, str(stock))
    from gateway.config import PlatformConfig
    from gateway.platform_registry import platform_registry
    from hermes_cli.plugins import get_plugin_manager
    from telegram import User
    from telegram.ext import Application, CommandHandler, ExtBot
    from telegram.request import HTTPXRequest

    sys.path.insert(0, str(ROOT))
    from installer import light_gateway as g

    sys.path.pop(0)
    rev = subprocess.check_output(["git", "-C", ROOT, "rev-parse", "HEAD"], text=True).strip()
    release = work / rev
    release.mkdir()
    # Install the selected source and dependency paths under a disposable release.
    source = release / "source"
    source.mkdir()
    payload = subprocess.check_output(["git", "-C", ROOT, "archive", "HEAD", "plugins"])
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        tar.extractall(source, filter="data")
    shutil.copytree(
        ROOT / "installer/light_plugin",
        source / "installer/light_plugin",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (release / "product").symlink_to(prefix / "product")
    (release / "worker").symlink_to(prefix / "worker")
    ctx = SimpleNamespace(
        product=PRODUCT,
        source=source,
        release=release,
        venv=release / "product",
        worker_venv=release / "worker",
        hermes_home=home,
        hermes_root=stock,
        gateway_python=Path(sys.executable),
        revision=rev,
    )
    (home / "config.yaml").write_text("plugins:\n  enabled: [backtest, other]\n")
    for dest, raw in g.plan(ctx).items():
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    g.verify(ctx)
    pkg = home / "plugins" / (PRODUCT + "-gateway")
    manager = get_plugin_manager()
    manager.discover_and_load()  # real stock selection + deferred platform factory
    assert manager._plugins[pkg.name].enabled and not manager._plugins[pkg.name].error
    adapter = platform_registry.create_adapter("telegram", PlatformConfig(token="1:test"))
    mode = g.preflight(ctx)
    loaded = manager._plugins[pkg.name]
    from hermes_cli.plugins import PluginContext

    loaded.module.register(PluginContext(loaded.manifest, manager))  # idempotent plugin registration
    if mode == "native":
        (factory,) = [f for f, n in manager.get_telegram_handler_factories() if n == pkg.name]
    else:
        factory = type(adapter)._bot.bind
    # Seed only preexisting prompt state in the product interpreter. The actual six bound
    # methods, PTB groups, authorize(), stock retry and network-free transport are unchanged.
    bridge = sys.modules[factory.__module__ + ".bridge"]
    boot = bridge._BOOT
    insert = """from _light_product import composition
    real=composition.compose
    def seeded(cfg):
        modules,attest,active=real(cfg)
        def pending(d,msg):
            if msg.text=='not-a-number' and str(msg.chat.id)==('100' if d=='trade' else '101'):
                m=modules[d];r=getattr(m,f'handle_{d}_text').__self__
                from tradecore.telegram.receipt_keyboard import telegram_actor_key
                key=telegram_actor_key(r,m._workflow._chat_key_from_message(msg),msg.from_user)
                if key in r._states:r._states[key].state='awaiting_volume' if d=='trade' else 'new_order_qty'
            return active(d,msg)
        return modules,attest,pending
    composition.compose=seeded
    """
    bridge._BOOT = boot.replace("asyncio.run(serve", insert + "asyncio.run(serve")
    os.environ["HERMES_TELEGRAM_DISABLE_FALLBACK_IPS"] = "1"
    adapter.set_authorization_check(lambda uid, *args, **kw: uid == "7")
    adapter._handle_text_message = AsyncMock()
    adapter._handle_callback_query = AsyncMock()
    adapter._on_platform_update = AsyncMock()
    if not hasattr(adapter, "_build_ptb_requests"):
        adapter._fallback_ips = lambda: ["127.0.0.1"]  # old inline builder otherwise probes public DoH
    sends = []
    apps = []
    backtest = AsyncMock()
    import types

    # Model an independent, already imported Backtest namespace, before the factory runs.
    for name in ("plugins.trade", "plugins.trade.backtest_wizard", "tradecore"):
        sys.modules[name] = types.ModuleType(name)
    before = {k: v for k, v in sys.modules.items() if k.startswith(("plugins.trade", "tradecore"))}
    paths = sys.path[:]

    async def post(self, endpoint, data=None, **kw):
        sends.append((endpoint, data))
        return (
            True
            if endpoint == "answerCallbackQuery"
            else {
                "message_id": 1,
                "date": 123,
                "chat": {"id": int(data["chat_id"]), "type": "private"},
                "text": data.get("text", ""),
            }
        )

    class Complete(BaseException):
        pass

    async def initialize(app):
        apps.append(app)
        app._initialized = True
        app.bot._bot_user = User(1, "test", True, username="offline")
        assert [
            next(iter(h.commands)) for h in app.handlers[-17391] if isinstance(h, CommandHandler)
        ] == ["trade", "tradespot"]
        factory(app, adapter)  # repeated app registration must not duplicate any handler
        assert len(app.handlers[-17391]) == 4
        g.verify_running(ctx, os.getpid())
        if len(apps) == 1:
            helper = pkg / "compat.py"
            measured = helper.read_bytes()
            try:
                helper.write_bytes(measured + b"\n# unexpected change\n")
                try:
                    g.verify_running(ctx, os.getpid())
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("drifted serving plugin passed receipt verification")
            finally:
                helper.write_bytes(measured)
        app.add_handler(CommandHandler("backtest", backtest), group=-100)
        for desk in ("trade", "tradespot"):
            for slot in ("command", "callback", "text"):
                before_count = len(sends)
                await app.process_update(update(app, desk, slot))
                events = sends[before_count:]
                assert any(e in ("sendMessage", "editMessageText") for e, _ in events), (
                    desk,
                    slot,
                    events,
                )
                if slot == "command":
                    assert desk + ":" in json.dumps(events[0][1]["reply_markup"])
                before_count = len(sends)
                await app.process_update(update(app, desk, slot, user=8))
                assert len(sends) == before_count
        before_count = adapter._handle_text_message.await_count
        await app.process_update(update(app, "unrelated", "text"))
        assert adapter._handle_text_message.await_count == before_count + 1
        n = adapter._handle_callback_query.await_count
        await app.process_update(update(app, "unrelated", "callback"))
        assert adapter._handle_callback_query.await_count == n + 1
        await app.process_update(update(app, "backtest", "command"))
        assert backtest.await_count == len(apps)
        if len(apps) == 1:
            raise OSError("fixture: force unchanged adapter to rebuild its app")
        raise Complete

    with (
        patch.object(ExtBot, "_post", post),
        patch.object(adapter, "_acquire_platform_lock", return_value=True),
        (
            patch.object(
                adapter,
                "_build_ptb_requests",
                new=AsyncMock(return_value=(HTTPXRequest(), HTTPXRequest())),
            )
            if hasattr(adapter, "_build_ptb_requests")
            else __import__("contextlib").nullcontext()
        ),
        patch.object(Application, "initialize", initialize),
        patch.object(Application, "shutdown", new=AsyncMock()),
    ):
        try:
            await adapter.connect()
        except Complete:
            pass
    assert len(apps) == 2 and apps[0] is not apps[1] and sys.path == paths
    assert {
        k: v for k, v in sys.modules.items() if k.startswith(("plugins.trade", "tradecore"))
    } == before
    print(
        "PASS",
        PRODUCT,
        "stock initial + replacement PTB apps; both desks command/callback/active-text; denied users, unrelated text and /backtest; host import isolation",
        flush=True,
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as t:
        asyncio.run(exercise(Path(t)))
