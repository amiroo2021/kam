"""Host PTB ingress; early group consumes only authorized product routes."""

import logging

GROUP = -17391
DESKS = ("trade", "tradespot")


class ScreenTransport:
    def __init__(self, app, adapter):
        self.app = app

    async def send(self, chat_id, text, *, metadata=None, **kwargs):
        return await self.send_inline_keyboard(chat_id, text, [], "trade", metadata=metadata)

    async def send_inline_keyboard(self, chat_id, text, buttons, callback_prefix, *, metadata=None):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        if callback_prefix not in DESKS:
            raise ValueError("unknown callback namespace")
        rows = []
        prefix = callback_prefix + ":"
        for row in buttons:
            keys = []
            for item in row:
                data = item["callback_data"]
                data = data if data.startswith(prefix) else prefix + data
                if len(data.encode()) > 64:
                    raise ValueError("callback exceeds Telegram limit")
                keys.append(InlineKeyboardButton(item["text"], callback_data=data))
            if keys:
                rows.append(keys)
        thread = (metadata or {}).get("thread_id")
        topic = {"message_thread_id": int(thread)} if thread is not None else {}
        return await self.app.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=InlineKeyboardMarkup(rows) if rows else None,
            **topic,
        )


def allowed(adapter, msg, actor):
    if msg is None or actor is None or actor.is_bot or not actor.id:
        return False
    source = adapter._source_from_message_for_auth(msg)
    if source.chat_type not in ("dm", "group", "forum") or not source.chat_id:
        return False
    extra = adapter.config.extra or {}
    local = extra.get("allow_from" if source.chat_type == "dm" else "group_allow_from")
    if local is not None:
        import inspect

        ids = inspect.getmodule(type(adapter))._coerce_allow_set(local)
        if "*" not in ids and str(actor.id) not in ids:
            return False
    import inspect

    scope = dict(chat_type=source.chat_type, chat_id=source.chat_id)
    if "thread_id" in inspect.signature(adapter._is_sender_authorized).parameters:
        scope["thread_id"] = source.thread_id
    elif source.thread_id is not None:
        return False  # Never discard a topic boundary to fit an older auth API.
    return adapter._is_sender_authorized(str(actor.id), **scope) is True


def guards(app, adapter, get_bridge):
    from telegram.ext import (
        ApplicationHandlerStop,
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        filters,
    )

    if adapter._app is not app or GROUP in app.handlers:
        raise RuntimeError("conflicting Telegram route owner")

    def route(desk, slot):
        async def handler(update, context):
            try:
                q = update.callback_query
                msg = q.message if q else update.message
                actor = q.from_user if q else getattr(msg, "from_user", None)
                if (
                    allowed(adapter, msg, actor)
                    and (q or not msg.sender_chat)
                    and app is adapter._app is context.application
                ):
                    target = q.data.split(":", 1)[0] if q else desk
                    bridge = get_bridge()
                    if bridge and await bridge.dispatch(target, slot, update):
                        raise ApplicationHandlerStop
            except ApplicationHandlerStop:
                raise
            except Exception as exc:
                logging.getLogger(__name__).warning("Telegram %s refused: %s", slot, type(exc).__name__)
                raise ApplicationHandlerStop
            if slot != "text":
                raise ApplicationHandlerStop

        return handler

    handlers = (
        *[CommandHandler(d, route(d, "command")) for d in DESKS],
        CallbackQueryHandler(route(None, "callback"), pattern=r"^(trade|tradespot):"),
        MessageHandler(
            filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, route(None, "text")
        ),
    )
    for h in handlers:
        app.add_handler(h, group=GROUP)
    if tuple(app.handlers[GROUP]) != handlers:
        raise RuntimeError("ambiguous product routes")
