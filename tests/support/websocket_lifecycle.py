import asyncio

from starlette.websockets import WebSocketDisconnect


class Viewer:
    def __init__(self, fault=None):
        self.fault = fault
        self.incoming = asyncio.Queue()
        self.sent = asyncio.Queue()
        self.sending = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()
        self.read_cancelled = asyncio.Event()
        self.write_cancelled = asyncio.Event()
        self.close_codes = []

    async def accept(self):
        pass

    async def send_json(self, payload):
        self.sending.set()
        if self.fault == "write-error":
            raise OSError("peer stopped reading")
        if self.fault in {"write-timeout", "queue-overload"}:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.write_cancelled.set()
                raise
        await self.sent.put(payload)

    async def receive(self):
        try:
            return await self.incoming.get()
        except asyncio.CancelledError:
            self.read_cancelled.set()
            raise

    async def receive_text(self):
        message = await self.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect()
        return message["text"]

    async def close(self, code=1000):
        self.close_codes.append(code)
        self.closed.set()
