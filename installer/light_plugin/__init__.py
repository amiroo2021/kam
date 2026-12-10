"""Native Telegram registration on the serving adapter; no registration on secondary profiles."""

from pathlib import Path


def register(ctx):
    import json
    import os
    import tempfile

    from hermes_constants import get_hermes_home

    from . import compat
    from .bridge import Bridge
    from .routes import guards

    directory = Path(__file__).parent
    cfg = json.loads((directory / "binding.json").read_bytes())
    home = Path(cfg["home"])
    receipt = home / "cache" / (cfg["product"] + "-gateway.json")
    if get_hermes_home().resolve() != home.resolve():
        raise RuntimeError("wrong Hermes profile")
    mode, cls, digest = compat.detect(Path(cfg["host"]), type(ctx))
    supplement = mode == "native" and compat.native_retry(cls)
    if mode == "anchored":
        cls = compat.serving_class(cfg["host"])
        compat.detect(Path(cfg["host"]), type(ctx), cls)
    engine = mounted = owner = None

    def attach(app, adapter):
        nonlocal engine, mounted
        if type(adapter).__dict__.get("connect") is None or Path(
            type(adapter).connect.__code__.co_filename
        ).resolve() != compat.source(cfg["host"]):
            raise RuntimeError("unexpected serving adapter")
        if mounted is app:
            return
        mounts = receipt.with_suffix(".mounted.json")
        mounted = None
        receipt.unlink(missing_ok=True)
        mounts.unlink(missing_ok=True)
        guards(app, adapter, lambda: engine if mounted is app else None)
        if not callable(getattr(adapter, "_authorization_check", None)):
            raise RuntimeError("gateway authorization not configured")
        mounting = mounts
        row = dict(
            binding=cfg,
            adapter_sha256=digest,
            pid=os.getpid(),
            generation=Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19],
            boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            routes=["trade", "tradespot", "callback", "active-text"],
        )
        receipt.parent.mkdir(parents=True, exist_ok=True)

        def record(target):
            with tempfile.NamedTemporaryFile(dir=receipt.parent, delete=False, mode="w") as f:
                json.dump(row, f)
            os.replace(f.name, target)

        record(mounting)
        try:
            if engine is None:
                engine = Bridge(cfg, directory)
            engine.mount(app)
            record(receipt)
            mounted = app
        except BaseException:
            mounting.unlink(missing_ok=True)
            raise

    def bind(app, adapter):
        nonlocal owner
        if get_hermes_home().resolve() != home.resolve() or getattr(adapter, "_owner_profile", None):
            return
        if owner is not None and owner is not adapter:
            raise RuntimeError("second primary adapter refused")
        if not supplement:
            owner = adapter
        elif owner is None:
            # Stock versions may run only their core registration hook on a rebuilt app.
            # Supplement this one adapter instance only; never replay unrelated factories.
            core = adapter._register_handlers

            def register_core(candidate):
                if candidate is not mounted and candidate is not app:
                    try:
                        attach(candidate, adapter)
                    except Exception as exc:
                        import logging

                        logging.getLogger(__name__).warning(
                            "product rebuild refused: %s", type(exc).__name__
                        )
                return core(
                    candidate
                )  # Backtest/other Hermes routes are never contingent on product health

            adapter._register_handlers = register_core
            owner = adapter
        attach(app, adapter)

    identity = (tuple(sorted(cfg.items())), digest)
    if mode == "native":
        from hermes_cli.plugins import get_plugin_manager

        existing = [
            f
            for f, name in get_plugin_manager().get_telegram_handler_factories()
            if name == directory.name
        ]
        if existing:
            if (
                len(existing) == 1
                and existing[0].__code__ == bind.__code__
                and getattr(existing[0], "_light_binding", None) == identity
            ):
                return
            raise RuntimeError("conflicting Telegram factory for this plugin")
        bind._light_binding = identity
        ctx.register_telegram_handler(bind)
    else:

        def detached(adapter):
            nonlocal mounted
            if adapter is owner and mounted is not None:
                mounted = None
                receipt.unlink(missing_ok=True)
                receipt.with_suffix(".mounted.json").unlink(missing_ok=True)

        compat.install(cls, bind, detached, identity)


# Installer API. Registration imports no installer libraries in the serving gateway.
def preflight(ctx):
    from ..light_gateway import preflight

    return preflight(ctx)


def plan(ctx):
    from ..light_gateway import plan

    return plan(ctx)


def shared_paths(ctx):
    from ..light_gateway import shared_paths

    return shared_paths(ctx)


def verify(ctx):
    from ..light_gateway import verify

    return verify(ctx)


def verify_running(ctx, pid):
    from ..light_gateway import verify_running

    return verify_running(ctx, pid)


def snapshot(ctx):
    from ..light_gateway import snapshot

    return snapshot(ctx)


def remove_selection(ctx, before):
    from ..light_gateway import remove_selection

    return remove_selection(ctx, before)
