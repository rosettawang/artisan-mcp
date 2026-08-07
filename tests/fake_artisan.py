"""A stand-in for Artisan's Kaleido WebSocket client.

Reproduces the handshake and polling loop from artisanlib/kaleido.py: ping until a
sid comes back, send the temperature unit, send the start guard, then poll
``RD A0`` and parse ``{sid,var:value,...}`` responses. Used to exercise the bridge
without launching the real application.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import websockets

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parent.parent))
from artisan_mcp import protocol  # noqa: E402


class FakeArtisan:
    def __init__(self, url: str = 'ws://127.0.0.1:8765/ws', unit: str = 'C') -> None:
        self.url = url
        self.unit = unit
        self.state: dict[str, Any] = {}
        self.events: list[str] = []
        self.polls = 0
        self._running = False

    async def _exchange(self, ws: Any, frame: str, timeout: float = 2.0) -> dict[str, Any] | None:
        await ws.send(frame)
        raw = await asyncio.wait_for(ws.recv(), timeout)
        text = raw if isinstance(raw, str) else raw.decode('utf-8')
        decoded = protocol.decode_response(text)
        if decoded is not None:
            sid = decoded.get('sid')
            if isinstance(sid, int):
                flag = protocol.event_flag(sid)
                if flag is not None:
                    self.events.append(flag)
            self.state.update(decoded)
        return decoded

    async def run(self, duration: float = 6.0, interval: float = 0.5) -> None:
        self._running = True
        async with websockets.connect(self.url, open_timeout=6) as ws:
            # handshake, exactly as Artisan does it
            for _ in range(10):
                if await self._exchange(ws, protocol.encode_request('PI')) is not None:
                    break
                await asyncio.sleep(1)
            await self._exchange(ws, protocol.encode_request('TU', self.unit))
            await self._exchange(ws, protocol.encode_request('SC', 'AR'))

            loop = asyncio.get_running_loop()
            deadline = loop.time() + duration
            while self._running and loop.time() < deadline:
                await self._exchange(ws, protocol.encode_request('RD', 'A0'))
                self.polls += 1
                await asyncio.sleep(interval)

            await self._exchange(ws, protocol.encode_request('CL', 'AR'))

    def stop(self) -> None:
        self._running = False


async def _main() -> None:
    client = FakeArtisan()
    await client.run(duration=float(sys.argv[1]) if len(sys.argv) > 1 else 6.0)
    print('polls:', client.polls)
    print('state:', client.state)
    print('events:', client.events)


if __name__ == '__main__':
    asyncio.run(_main())
