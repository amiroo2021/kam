"""Stock Telegram registration contracts. No product imports or host source writes."""

import ast
import hashlib
import importlib
import inspect
import re
from pathlib import Path

PATHS = ("plugins/platforms/telegram/adapter.py", "gateway/platforms/telegram.py")
_BUILD = "self._app = builder.build()"
_BOT = "self._bot = self._app.bot"


def source(root):
    files = [Path(root) / name for name in PATHS if (Path(root) / name).is_file()]
    # A forwarding stub does not define another adapter.
    files = [p for p in files if re.search(rb"^class TelegramAdapter\b", p.read_bytes(), re.MULTILINE)]
    if len(files) != 1 or files[0].resolve() != files[0]:
        raise RuntimeError("missing or ambiguous stock Telegram adapter source")
    return files[0]


def anchors(raw):
    """Verify the two inline PTB build sites (initial and the retry finally)."""
    tree = ast.parse(raw)
    (cls,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TelegramAdapter"]
    (connect,) = [n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "connect"]
    writes = [
        n
        for n in ast.walk(cls)
        if isinstance(n, ast.Attribute)
        and isinstance(n.ctx, (ast.Store, ast.Del))
        and ast.unparse(n.value) == "self"
        and n.attr in ("_app", "_bot")
    ]
    relevant = [
        n
        for n in ast.walk(cls)
        if isinstance(n, (ast.Assign, ast.AnnAssign))
        and getattr(n, "value", None) is not None
        and any(t is w for t in getattr(n, "targets", [getattr(n, "target", None)]) for w in writes)
    ]
    pairs = [n for n in relevant if not (isinstance(n.value, ast.Constant) and n.value.value is None)]
    if len(relevant) != len(writes) or sorted(map(ast.unparse, pairs)) != sorted([_BUILD, _BOT] * 2):
        raise RuntimeError("unknown Telegram app/bot writers")

    def site(block):
        return sum(
            isinstance(a, ast.Assign)
            and ast.unparse(a) == _BUILD
            and ast.unparse(b) == _BOT
            and ast.unparse(c)
            == "self._app.add_handler(TelegramMessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_text_message))"
            for a, b, c in zip(block, block[1:], block[2:])
        )

    for outer in connect.body:
        if not isinstance(outer, ast.Try) or site(outer.body) != 1:
            continue
        for loop in outer.body:
            if not isinstance(loop, ast.For) or ast.unparse(loop.target) != "_attempt":
                continue
            for attempt in loop.body:
                if not isinstance(attempt, ast.Try) or not any(
                    isinstance(n, ast.Call) and ast.unparse(n.func) == "self._app.initialize"
                    for b in attempt.body
                    for n in ast.walk(b)
                ):
                    continue
                for retry in attempt.finalbody:
                    if (
                        isinstance(retry, ast.If)
                        and ast.unparse(retry.test) == "rebuild_app and _attempt < _max_connect - 1"
                        and site(retry.body) == 1
                    ):
                        return
    raise RuntimeError("missing stock Telegram initial/retry registration anchors")


def native_retry(cls):
    """Only supplement stock that omits its factory call on the replacement app."""
    import textwrap

    sites = []
    for name in ("connect", "_initialize_app_with_retries"):
        method = getattr(cls, name, None)
        if method is None:
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
        for n in ast.walk(tree):
            for _, block in ast.iter_fields(n):
                if not isinstance(block, list):
                    continue
                for i, stmt in enumerate(block):
                    if not isinstance(stmt, ast.Assign) or ast.unparse(stmt) != _BUILD:
                        continue
                    after = list(map(ast.unparse, block[i + 1 : i + 4]))
                    wired = after[:3] == [
                        _BOT,
                        "self._wire_plugin_handlers(self._app)",
                        "self._register_handlers(self._app)",
                    ]
                    if not wired and after[:2] != [_BOT, "self._register_handlers(self._app)"]:
                        raise RuntimeError("unrecognized native Telegram registration order")
                    retry = i > 0 and ast.unparse(block[i - 1]) == "old_app = self._app"
                    sites.append((retry, wired))
    if sites.count((False, True)) != 1 or len(sites) != 2 or not any(retry for retry, _ in sites):
        raise RuntimeError("ambiguous native Telegram retry registration")
    return (True, False) in sites


def detect(root, context_class, adapter=None):
    path = source(root)
    raw = path.read_bytes()
    if re.search(
        rb"""\b(?:handle_trade(?:spot)?_(?:command|callback|text)|tradespot_wizard)\b|["']/?trade(?:spot)?(?::|["'])""",
        raw,
        re.IGNORECASE,
    ):
        raise RuntimeError("conflicting Telegram trade route in adapter")
    mod = (
        importlib.import_module(".".join(path.relative_to(root).with_suffix("").parts))
        if adapter is None
        else inspect.getmodule(adapter)
    )
    cls = mod.TelegramAdapter
    if Path(inspect.getfile(cls)).resolve() != path or (adapter is not None and adapter is not cls):
        raise RuntimeError("Telegram adapter originates outside selected host")
    if not all(
        callable(getattr(cls, n, None))
        for n in ("_source_from_message_for_auth", "_is_sender_authorized")
    ):
        raise RuntimeError("missing Telegram authorization API")
    try:
        inspect.signature(cls._is_sender_authorized).bind(None, "actor", chat_type="dm", chat_id="chat")
        inspect.signature(cls._source_from_message_for_auth).bind(None, object())
    except TypeError as exc:
        raise RuntimeError("unsupported Telegram authorization signature") from exc
    api = callable(getattr(context_class, "register_telegram_handler", None))
    core = callable(getattr(cls, "_register_handlers", None))
    if api != core:
        raise RuntimeError("partial Telegram registration API")
    if api:
        native_retry(cls)
    else:
        if path.relative_to(root).as_posix() != PATHS[0]:
            raise RuntimeError("pre-migration adapter lacks a proven serving factory")
        anchors(raw)
    return ("native" if api else "anchored"), cls, hashlib.sha256(raw).hexdigest()


def serving_class(root):
    # The bundled loader uses a namespaced module; importing the canonical path
    # alone can return a DIFFERENT class which never serves Telegram updates.
    from gateway.platform_registry import platform_registry

    entry = platform_registry.get("telegram")
    factory = getattr(entry, "adapter_factory", None)
    mod = inspect.getmodule(factory)
    if (
        mod is None
        or factory is not getattr(mod, "_build_adapter", None)
        or Path(inspect.getfile(factory)).resolve() != source(root)
        or "adapter = TelegramAdapter(config)" not in inspect.getsource(factory)
    ):
        raise RuntimeError("unknown serving Telegram adapter factory")
    return mod.TelegramAdapter


class BotBinding:
    """Preserve the stock instance field; observe only its proven assignment sites."""

    def __init__(self, bind, detached, identity):
        self.bind, self.detached, self.identity = bind, detached, identity

    def __get__(self, adapter, owner=None):
        if adapter is None:
            return self
        try:
            return vars(adapter)["_bot"]
        except KeyError:
            raise AttributeError("_bot") from None

    def __set__(self, adapter, bot):
        vars(adapter)["_bot"] = bot
        if bot is None:
            self.detached(adapter)
        else:
            app = adapter._app
            if app.bot is not bot:
                raise RuntimeError("unexpected Telegram bot assignment")
            try:
                self.bind(app, adapter)
            except Exception as exc:
                import logging

                logging.getLogger(__name__).error(
                    "product Telegram mount refused: %s", type(exc).__name__
                )


def install(cls, bind, detached, identity):
    missing = object()
    old = inspect.getattr_static(cls, "_bot", missing)
    if old is not missing:
        if (
            type(old).__module__ == __name__
            and type(old).__name__ == "BotBinding"
            and old.bind.__code__ == bind.__code__
            and old.identity == identity
        ):
            return  # rediscovery of exactly the same installed binding
        raise RuntimeError("Telegram bot field already has an owner")
    cls._bot = BotBinding(bind, detached, identity)
