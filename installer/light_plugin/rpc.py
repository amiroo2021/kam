"""Bidirectional requests on an anonymous socketpair inside the gateway PID."""

import asyncio
import itertools
import json


class Peer:
    def __init__(self, handle):
        self.handle = handle
        self.pending = {}
        self.tasks = set()
        self.ids = itertools.count(1)

    async def open(self, sock):
        self.reader, self.writer = await asyncio.open_connection(sock=sock, limit=1024 * 1024)
        self.pump = asyncio.create_task(self._receive())
        return self

    async def _send(self, msg):
        self.writer.write(json.dumps(msg, separators=(",", ":"), allow_nan=False).encode() + b"\n")
        await self.writer.drain()

    async def request(self, *args):
        if self.pump.done():
            raise RuntimeError("product interpreter disconnected")
        i = next(self.ids)
        fut = self.pending[i] = asyncio.get_running_loop().create_future()
        try:
            await self._send({"id": i, "call": args})
            return await fut
        finally:
            self.pending.pop(i, None)

    async def _answer(self, i, args):
        try:
            reply = {"result": await self.handle(*args)}
        except Exception as e:
            reply = {"error": type(e).__name__}  # never transmit/log credential or request contents
        await self._send({"id": i, **reply})

    async def _receive(self):
        try:
            while raw := await self.reader.readline():
                msg = json.loads(raw)
                i = msg["id"]
                if "call" in msg:
                    task = asyncio.create_task(self._answer(i, msg["call"]))
                    self.tasks.add(task)
                    task.add_done_callback(self.tasks.discard)
                else:
                    fut = self.pending.get(i)
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RuntimeError("product call refused: " + msg["error"]))
                        else:
                            fut.set_result(msg["result"])
        finally:
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("product interpreter disconnected"))
            self.writer.close()
