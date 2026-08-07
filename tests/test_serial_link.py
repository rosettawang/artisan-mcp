"""Exercise SerialLink over a real PTY, with a fake Kaleido machine answering.

This covers the same code path used against the roaster -- pyserial open,
newline-framed write/readline, timeout handling -- without needing hardware.

Run:  .venv/bin/python tests/test_serial_link.py
"""

from __future__ import annotations

import asyncio
import os
import pty
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artisan_mcp import protocol                  # noqa: E402
from artisan_mcp.bridge import Bridge             # noqa: E402
from artisan_mcp.roaster import SerialLink        # noqa: E402
from artisan_mcp.safety import Guard, Limits      # noqa: E402

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = '') -> None:
    (PASSED if condition else FAILED).append(name)
    print(f'  {"PASS" if condition else "FAIL"}  {name}  {"" if condition else detail}')


class FakeMachine(threading.Thread):
    """Answers Kaleido requests on the master end of a PTY."""

    daemon = True

    def __init__(self, master_fd: int) -> None:
        super().__init__()
        self.fd = master_fd
        self.running = True
        self.silent = False
        self.seen: list[str] = []
        self.state = {'BT': 205.4, 'ET': 231.2, 'AT': 22.0, 'TS': 0.0,
                      'HP': 40, 'FC': 55, 'RC': 30, 'AH': 0, 'HS': 1}

    def run(self) -> None:
        buf = b''
        while self.running:
            try:
                chunk = os.read(self.fd, 256)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b'\n' in buf:
                line, _, buf = buf.partition(b'\n')
                self._answer(line.decode('utf-8', 'replace').strip())

    def _answer(self, frame: str) -> None:
        parsed = protocol.decode_request(frame)
        if parsed is None:
            return
        tag, value = parsed
        self.seen.append(frame)
        if self.silent:
            return
        if tag == 'PI':
            body = {'SN': 'FAKE-KALEIDO'}
        elif tag == 'RD':
            body = dict(self.state)
        elif tag in protocol.WRITABLE and value is not None:
            self.state[tag] = int(float(value)) if protocol.is_int_var(tag) else float(value)
            body = {tag: self.state[tag]}
        else:
            body = {}
        os.write(self.fd, (protocol.encode_response(0x10, body) + '\n').encode('utf-8'))


async def main() -> int:
    print('SerialLink over a PTY with a fake Kaleido machine')
    master_fd, slave_fd = pty.openpty()
    slave_path = os.ttyname(slave_fd)
    machine = FakeMachine(master_fd)
    machine.start()

    link = SerialLink(slave_path, baudrate=57600, timeout=0.6)
    await link.start()
    check('serial port opens', link.connected is True)

    r = await link.request(protocol.encode_request('PI'), timeout=2.0)
    decoded = protocol.decode_response(r or '')
    check('ping answered', decoded is not None and decoded.get('SN') == 'FAKE-KALEIDO', repr(r))

    r = await link.request(protocol.encode_request('RD', 'A0'), timeout=2.0)
    decoded = protocol.decode_response(r or '') or {}
    check('data read returns BT/ET', decoded.get('BT') == 205.4 and decoded.get('ET') == 231.2, repr(r))
    check('exact frame sent to machine', '{[RD A0]}' in machine.seen, str(machine.seen))

    r = await link.request(protocol.encode_request('HP', 45), timeout=2.0)
    decoded = protocol.decode_response(r or '') or {}
    check('actuator write acknowledged', decoded.get('HP') == 45, repr(r))

    machine.silent = True
    r = await link.request(protocol.encode_request('PI'), timeout=1.0)
    check('silent machine yields None, no hang', r is None, repr(r))
    machine.silent = False

    # Bridge.probe() over the same link, which is what the hardware run does.
    guard = Guard(limits=Limits(), audit_path=None)
    bridge = Bridge(link, guard, host='127.0.0.1', port=8804)
    result = await bridge.probe()
    check('bridge probe succeeds over serial', result['ok'] is True, str(result)[:250])
    check('probe reports BT', result['machine']['BT'] == 205.4, str(result['machine']))
    check('probe reports heater/fan', result['machine']['heater_pct'] == 45
          and result['machine']['fan_pct'] == 55, str(result['machine']))
    check('probe read serial number', result['machine']['serial_number'] == 'FAKE-KALEIDO',
          str(result['machine']))
    check('probe sent no config frames',
          not any(f.startswith(('{[TU', '{[SC', '{[CL')) for f in machine.seen), str(machine.seen))

    await link.stop()
    check('serial port closes', link.connected is False)

    machine.running = False
    os.close(slave_fd)

    print(f'\n{len(PASSED)} passed, {len(FAILED)} failed')
    for f in FAILED:
        print('  -', f)
    return 1 if FAILED else 0


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
