"""Long-lived bridge daemon.

Kept separate from the MCP server on purpose. The MCP server's lifetime is the
Claude session; a roast is 12-20 minutes of a machine full of hot coffee. If the
two shared a process, restarting Claude would drop Artisan's device connection
mid-roast. So the daemon owns the machine link and outlives any client.

Clients (the MCP server) talk to it over a Unix socket with one JSON object per
line.
"""

#
# LICENSE
# This file is part of artisan-mcp. It is free software: you can redistribute it
# and/or modify it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See the LICENSE file.
#
# AGPLv3 rather than a permissive licence because this work derives from Artisan
# (artisan-roaster-scope/artisan), which is AGPLv3 -- see protocol.py, whose
# framing is taken from artisanlib/kaleido.py.
#


from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Any, Final

from .bridge import Bridge
from .framelog import FrameLog
from .roaster import SerialLink, SimulatorLink
from .safety import Guard, load_limits

_log: Final[logging.Logger] = logging.getLogger(__name__)

STATE_DIR: Final[Path] = Path(os.path.expanduser('~/.artisan-mcp'))
SOCKET_PATH: Final[Path] = STATE_DIR / 'control.sock'
AUDIT_PATH: Final[Path] = STATE_DIR / 'audit.log'
LOG_PATH: Final[Path] = STATE_DIR / 'daemon.log'


class ControlServer:
    """JSON-lines control plane for the bridge."""

    def __init__(self, bridge: Bridge, socket_path: Path = SOCKET_PATH) -> None:
        self.bridge = bridge
        self.socket_path = socket_path
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        self._server = await asyncio.start_unix_server(self._handle, path=str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        _log.info('control socket at %s', self.socket_path)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while not reader.at_eof():
                line = await reader.readline()
                if not line:
                    break
                try:
                    request = json.loads(line)
                except json.JSONDecodeError as e:
                    response: dict[str, Any] = {'ok': False, 'error': f'bad JSON: {e}'}
                else:
                    response = await self.dispatch(request)
                writer.write((json.dumps(response) + '\n').encode('utf-8'))
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get('op')
        b = self.bridge
        try:
            if op == 'status':
                return {'ok': True, **b.status()}
            if op == 'write':
                return await b.write(str(request['var']), float(request['value']))
            if op == 'arm':
                decision = b.guard.arm(float(request.get('minutes', 15)), str(request.get('note', '')))
                return {'ok': decision.allowed, 'error': None if decision.allowed else decision.reason,
                        'note': decision.reason, 'safety': b.guard.describe()}
            if op == 'disarm':
                b.guard.disarm()
                return {'ok': True, 'safety': b.guard.describe()}
            if op == 'probe':
                return await b.probe()
            if op == 'emergency_stop':
                return await b.emergency_stop()
            if op == 'cooling_off':
                return await b.cooling_off('manual')
            if op == 'slide_to_bean_temp':
                return b.slide_to_bean_temp()
            if op == 'slide_clear':
                return b.slide_clear()
            if op == 'mark_event':
                return b.mark_event(str(request['event']))
            if op == 'sim_charge':
                if not isinstance(b.link, SimulatorLink):
                    return {'ok': False, 'error': 'not running against the simulator'}
                b.link.charge()
                return {'ok': True, 'note': 'simulated charge'}
            if op == 'ping':
                return {'ok': True}
            return {'ok': False, 'error': f'unknown op {op!r}'}
        except KeyError as e:
            return {'ok': False, 'error': f'missing field {e}'}
        except (TypeError, ValueError) as e:
            return {'ok': False, 'error': str(e)}
        except Exception as e:  # pylint: disable=broad-except
            _log.exception('dispatch failed')
            return {'ok': False, 'error': f'{type(e).__name__}: {e}'}


def build_bridge(args: argparse.Namespace) -> Bridge:
    guard = Guard(limits=load_limits(), audit_path=AUDIT_PATH)
    # Frame capture: the only way to answer who cuts the heat at ~165 C.
    # See specs/heat-cutoff-override.html Phase 1.
    framelog = FrameLog(enabled=not args.no_frame_log)
    if args.simulate:
        link = SimulatorLink()
    else:
        link = SerialLink(args.serial_port, args.baudrate, args.serial_timeout, framelog=framelog)
    return Bridge(link, guard, host=args.ws_host, port=args.ws_port, path=args.ws_path)


async def run(args: argparse.Namespace) -> int:
    bridge = build_bridge(args)
    control = ControlServer(bridge)
    try:
        await bridge.start()
    except Exception as e:  # pylint: disable=broad-except
        # Most failures here are the serial port, not the WebSocket server, and a
        # traceback tells the operator nothing actionable.
        _log.error('could not start bridge: %s: %s', type(e).__name__, e)
        print(f'error: could not start bridge: {type(e).__name__}: {e}', file=sys.stderr)
        if not args.simulate:
            print(f'\nRun this to find out why:\n  {Path(__file__).parent.parent / "doctor"} '
                  f'{args.serial_port}\n', file=sys.stderr)
        return 1
    await control.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    mode = 'SIMULATOR' if args.simulate else f'serial {args.serial_port}'
    print(f'artisan-mcp bridge running: {mode} <- ws://{args.ws_host}:{args.ws_port}/{args.ws_path}', flush=True)
    _log.info('daemon ready (%s)', mode)

    await stop.wait()
    _log.info('shutting down')
    await control.stop()
    await bridge.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog='artisan-mcp-bridge', description=__doc__)
    p.add_argument('--simulate', action='store_true',
                   help='use the built-in thermal simulator instead of real hardware')
    p.add_argument('--serial-port', default='/dev/cu.usbserial-0001', help='roaster serial device')
    p.add_argument('--baudrate', type=int, default=57600)
    p.add_argument('--serial-timeout', type=float, default=0.6)
    p.add_argument('--ws-host', default='127.0.0.1', help='address Artisan connects to')
    p.add_argument('--ws-port', type=int, default=8765)
    p.add_argument('--ws-path', default='ws', help="must match Artisan's Kaleido path (default 'ws')")
    p.add_argument('--no-frame-log', action='store_true',
                   help='disable wire capture to ~/.artisan-mcp/frames.jsonl')
    p.add_argument('--verbose', action='store_true')
    args = p.parse_args(argv)

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)-7s %(name)s %(message)s',
        handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler(sys.stderr)],
    )
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
