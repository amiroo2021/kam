"""Product-side presentation bridge. No HTTP transport, token, polling or listener."""

import asyncio
import contextvars
import json
import logging
from types import SimpleNamespace

from .rpc import Peer
from .routes import ScreenTransport


async def serve(cfg, data, control):
    from telegram import Bot, Update
    from telegram.request import BaseRequest
    from .composition import compose

    epoch = contextvars.ContextVar("application_epoch")

    class HostRequest(BaseRequest):
        read_timeout = 30

        async def initialize(self):
            pass

        async def shutdown(self):
            pass

        async def do_request(self, url, method, request_data=None, **kwargs):
            if request_data and request_data.contains_files:
                raise ValueError("unsupported Telegram upload")
            result = await peer.request(
                epoch.get(), url.rsplit("/", 1)[-1], request_data.parameters if request_data else {}
            )
            return 200, json.dumps({"ok": True, "result": result}).encode()

    # A PTB object for decoding/answering updates, NOT an independent Telegram client:
    # both transport slots only forward to the gateway and never see a Telegram token.
    bot = Bot("1:local", request=HostRequest(), get_updates_request=HostRequest())
    screen = ScreenTransport(SimpleNamespace(bot=bot), None)
    modules, attest, has_session = compose(cfg)

    async def dispatch(generation, desk, slot, body):
        epoch.set(generation)
        if slot == "active":
            chat, topic, actor = body
            scope = SimpleNamespace(
                chat=SimpleNamespace(id=chat),
                message_thread_id=topic,
                from_user=SimpleNamespace(id=actor),
                text=None,
            )
            return any(has_session(d, scope) for d in modules)
        update = Update.de_json(body, bot)
        if slot == "text":
            for name, module in modules.items():
                if has_session(name, update.message) and await getattr(module, f"handle_{name}_text")(
                    screen, update.message
                ):
                    return True
            return False
        fn = getattr(modules[desk], f"handle_{desk}_{slot}")
        if slot == "command":
            await fn(screen, update.message)
        elif slot == "callback":
            await fn(screen, update.callback_query, update.callback_query.data)
        else:
            raise ValueError("unknown route")
        return True

    peer = await Peer(dispatch).open(data)
    loop = asyncio.get_running_loop()
    control.setblocking(False)
    try:
        while await loop.sock_recv(control, 1) == b"A":
            try:
                attest()
            except Exception as exc:
                logging.getLogger(__name__).error("serving attestation refused: %s", type(exc).__name__)
                await loop.sock_sendall(control, b"N")
            else:
                await loop.sock_sendall(control, b"Y")
    finally:
        peer.writer.close()
        await peer.writer.wait_closed()
