"""Tests for wire capture.

The capture exists to answer one question: when AH goes to 0 at ~165 C, did
Artisan send {[AH 0]} or did the machine volunteer AH:0? So the property that
matters most is that a write from Artisan is never confusable with a write the
bridge injected.

Run:  .venv/bin/python tests/test_framelog.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artisan_mcp.framelog import FrameLog          # noqa: E402
from artisan_mcp.bridge import Bridge              # noqa: E402
from artisan_mcp.roaster import SerialLink         # noqa: E402
from artisan_mcp.safety import Guard, Limits       # noqa: E402

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = '') -> None:
    (PASSED if cond else FAILED).append(name)
    print(f'  {"PASS" if cond else "FAIL"}  {name}  {"" if cond else detail}')


def read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def test_basics() -> None:
    print('\nframe log basics')
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / 'frames.jsonl'
        fl = FrameLog(path=p)
        fl.append('out', 'artisan', '{[RD A0]}\n')
        fl.append('in', 'machine', '{0,BT:210.5}')
        rows = read(p)
        check('two frames written', len(rows) == 2, str(len(rows)))
        check('newline stripped from frame', rows[0]['frame'] == '{[RD A0]}', repr(rows[0]['frame']))
        check('direction recorded', [r['dir'] for r in rows] == ['out', 'in'])
        check('source recorded', [r['source'] for r in rows] == ['artisan', 'machine'])
        check('wall clock present', all(isinstance(r['t'], float) for r in rows))
        check('monotonic offset present', all(isinstance(r['mono'], float) for r in rows))
        check('monotonic starts near zero', rows[0]['mono'] < 1.0, str(rows[0]['mono']))

        fl.append('out', 'bridge', None)
        check('None frame is not written', len(read(p)) == 2)

        fl2 = FrameLog(path=Path(d) / 'off.jsonl', enabled=False)
        fl2.append('out', 'artisan', '{[PI]}')
        check('disabled log writes nothing', not (Path(d) / 'off.jsonl').exists())

        check('stats report counts', fl.stats()['frames_written'] == 2, str(fl.stats()))


def test_never_raises() -> None:
    print('\nfailure containment')
    # A directory where the file should be: every write fails, nothing propagates.
    with tempfile.TemporaryDirectory() as d:
        blocked = Path(d) / 'frames.jsonl'
        blocked.mkdir()
        fl = FrameLog(path=blocked)
        for _ in range(5):
            fl.append('out', 'artisan', '{[PI]}')   # must not raise
        check('write failures are swallowed', fl.stats()['write_failures'] == 5, str(fl.stats()))
        check('capture failure never raises', True)


def test_rotation() -> None:
    print('\nrotation')
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / 'frames.jsonl'
        fl = FrameLog(path=p, max_bytes=400)
        for i in range(40):
            fl.append('out', 'artisan', f'{{[RD A{i}]}}')
        check('rolled over to .1', (Path(d) / 'frames.jsonl.1').exists())
        check('current file kept small', p.stat().st_size < 400 * 3, str(p.stat().st_size))
        fl2 = FrameLog(path=p, max_bytes=400)
        for i in range(40):
            fl2.append('out', 'artisan', f'{{[RD B{i}]}}')
        check('second rollover replaces the old .1', (Path(d) / 'frames.jsonl.1').exists())
        check('only one generation kept', not (Path(d) / 'frames.jsonl.2').exists())


async def test_through_the_link() -> None:
    print('\nthrough SerialLink and Bridge (PTY, fake machine)')
    import pty
    import threading

    from artisan_mcp import protocol

    master, slave = pty.openpty()
    running = True

    def machine() -> None:
        buf = b''
        while running:
            try:
                chunk = os.read(master, 256)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b'\n' in buf:
                line, _, buf = buf.partition(b'\n')
                parsed = protocol.decode_request(line.decode())
                if parsed is None:
                    continue
                tag = parsed[0]
                body = {'BT': 210.0, 'AH': 1} if tag == 'RD' else ({'AH': 0} if tag == 'AH' else {})
                os.write(master, (protocol.encode_response(0x10, body) + '\n').encode())

    threading.Thread(target=machine, daemon=True).start()

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / 'frames.jsonl'
        fl = FrameLog(path=p)
        link = SerialLink(os.ttyname(slave), 57600, 0.6, framelog=fl)
        await link.start()
        bridge = Bridge(link, Guard(limits=Limits()), port=8891)

        await bridge._relay(protocol.encode_request('RD', 'A0'))       # Artisan's own poll
        bridge.unit = 'C'
        bridge.guard.arm(5, 'test')
        await bridge.write('AH', 0)                                     # the bridge injecting

        rows = read(p)
        outs = [r for r in rows if r['dir'] == 'out']
        check('both requests captured', len(outs) == 2, str(len(outs)))
        check('Artisan poll tagged artisan', outs[0]['source'] == 'artisan', str(outs[0]))
        check('injected write tagged bridge', outs[1]['source'] == 'bridge', str(outs[1]))
        check('the AH write is attributable', outs[1]['frame'] == '{[AH 0]}', repr(outs[1]['frame']))
        ins = [r for r in rows if r['dir'] == 'in']
        check('responses tagged machine', all(r['source'] == 'machine' for r in ins), str(ins))
        check('a machine AH:0 is distinguishable from a written one',
              any('AH:0' in r['frame'] for r in ins) and outs[1]['source'] == 'bridge')
        check('frames are ordered by monotonic time',
              [r['mono'] for r in rows] == sorted(r['mono'] for r in rows))
        await link.stop()

    running = False
    os.close(slave)


def main() -> int:
    test_basics()
    test_never_raises()
    test_rotation()
    asyncio.run(test_through_the_link())
    print(f'\n{len(PASSED)} passed, {len(FAILED)} failed')
    for f in FAILED:
        print('  -', f)
    return 1 if FAILED else 0


if __name__ == '__main__':
    raise SystemExit(main())
