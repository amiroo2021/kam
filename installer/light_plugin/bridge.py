"""Run the genuine product imports in a separate interpreter, not another process.

The wheel uses absolute plugins.trade imports and its verifier measures those names.
No product path, finder, SDK, credential, or sys.modules alias enters Hermes.
"""

import asyncio
import json
import socket
import sys
import threading

from .rpc import Peer


class Bridge:
    def __init__(self, binding, directory):
        import _xxsubinterpreters as interpreters

        if sys.version_info[:2] != (3, 11):
            raise RuntimeError("same-process product requires the installed CPython 3.11 ABI")
        self.app = None
        self.epoch = 0
        self.start = None
        self.data, child = socket.socketpair()
        self.control, ctl = socket.socketpair()
        self.control.settimeout(90)
        # Bare FDs are owned by the product interpreter once run_string starts.
        args = dict(
            folder=str(directory), conf=json.dumps(binding), data=child.detach(), ctl=ctl.detach()
        )

        def run():
            i = interpreters.create(isolated=False)  # wheel needs normal SDK threads/subprocess support
            try:
                interpreters.run_string(i, _BOOT, args)
            finally:
                interpreters.destroy(i)

        self.thread = threading.Thread(target=run, name=binding["product"] + "-telegram", daemon=True)
        self.thread.start()
        threading._register_atexit(self.close)

    def mount(self, app):
        self.epoch += 1
        self.app = None
        self.control.sendall(b"A")
        if self.control.recv(1) != b"Y":
            raise RuntimeError("product startup or serving attestation failed")
        self.app = app

    async def _bot_call(self, epoch, method, data):
        if (
            self.app is None
            or epoch != self.epoch
            or method not in ("sendMessage", "editMessageText", "answerCallbackQuery")
        ):
            raise RuntimeError("stale application or unsupported bot method")
        # Use the owning application's initialized PTB bot and its existing request pool.
        return await self.app.bot._post(method, data)

    async def dispatch(self, desk, slot, update):
        generation = self.epoch
        if not self.start:
            self.start = asyncio.create_task(Peer(self._bot_call).open(self.data))
        peer = await self.start
        if slot == "text":
            msg = update.message
            # Do not disclose ordinary Hermes messages to the product interpreter.
            key = [msg.chat.id, msg.message_thread_id, msg.from_user.id]
            if not await peer.request(generation, None, "active", key):
                return False
        if generation != self.epoch:
            raise RuntimeError("stale Telegram application")
        return await peer.request(generation, desk, slot, update.to_dict())

    def close(self):
        if self.control.fileno() < 0:
            return
        self.app = None
        try:
            self.control.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.control.close()
        self.thread.join(10)
        if self.start is None:
            self.data.close()


_BOOT = """
import sys
# CPython 3.11's C asyncio accelerator shares running-loop state across interpreters.
# Use stdlib's Python implementation in THIS interpreter only.
sys.modules['_asyncio']=None
sys.dont_write_bytecode=True
import os,json,socket
from pathlib import Path
control=socket.socket(fileno=ctl)
try:
    cfg=json.loads(conf); site=Path(cfg['venv'])/'lib/python3.11/site-packages'
    if not (site/'tradecore/__init__.py').is_file(): raise RuntimeError('missing product installation')
    sys.path[:0]=[cfg['source'],str(site),str(Path(folder).parent),cfg['host']]
    import plugins
    plugins.__path__.append(str(Path(cfg['host'])/'plugins'))
    # Private environment mapping; do not call putenv or edit the host gateway environment.
    from collections import ChainMap
    os.environ=ChainMap({'TRADECORE_APEX_SDK_PYTHON':str(Path(cfg['worker'])/'bin/python')},os.environ)
    import importlib.util
    spec=importlib.util.spec_from_file_location('_light_product',Path(folder)/'__init__.py', submodule_search_locations=[folder])
    pkg=importlib.util.module_from_spec(spec);sys.modules[spec.name]=pkg;spec.loader.exec_module(pkg)
    from _light_product.engine import serve
    import asyncio
    asyncio.run(serve(cfg,socket.socket(fileno=data),control))
except BaseException as exc:
    import logging
    logging.getLogger('light_gateway').error('product interpreter refused: %s', type(exc).__name__)
    try: control.sendall(b'N')
    except OSError: pass
finally: control.close()
"""
