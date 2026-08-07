"""Diagnose the roaster serial connection.

Run:  ./doctor [/dev/cu.usbserial-0001]

Checks the things that actually go wrong, in the order they go wrong, and prints
the remediation for the first failure rather than a traceback.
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

import os
import subprocess
import sys
import termios
from pathlib import Path

DEFAULT_PORT = '/dev/cu.usbserial-0001'


def _ok(msg: str) -> None:
    print(f'  ok    {msg}')


def _bad(msg: str, fix: str) -> None:
    print(f'  FAIL  {msg}\n\n  {fix}\n')


def _holders(port: str) -> list[str]:
    try:
        out = subprocess.run(['lsof', port], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [ln.split()[0] for ln in out.splitlines()[1:] if ln.strip()]


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    port = argv[0] if argv else DEFAULT_PORT
    print(f'checking {port}\n')

    # 1. Does the device node exist?
    if not Path(port).exists():
        candidates = sorted(str(p) for p in Path('/dev').glob('cu.usb*'))
        _bad(
            'the device node does not exist',
            'The USB adapter is not connected, or not enumerated. Plug the roaster in.\n'
            + (f'  Ports that do exist: {", ".join(candidates)}' if candidates
               else '  No /dev/cu.usb* ports exist at all.'),
        )
        return 1
    _ok('device node exists')

    # 2. Is anything else holding it?
    holders = _holders(port)
    if holders:
        _bad(
            f'the port is held by: {", ".join(sorted(set(holders)))}',
            'Only one process can own the serial port. If that is Artisan, either turn its\n'
            '  sampling OFF, or switch Artisan to Kaleido over network so the bridge can own\n'
            '  the port instead (Config > Device > Kaleido, host 127.0.0.1, port 8765).',
        )
        return 1
    _ok('port is not held by another process')

    # 3. Can we open it and read its current settings?
    try:
        fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as e:
        _bad(f'cannot open the port ({e})',
             'Check permissions on the device node, then unplug and replug the USB cable.')
        return 1
    try:
        try:
            attrs = termios.tcgetattr(fd)
            _ok(f'port opens; current speed {attrs[4]} baud')
        except termios.error as e:
            _bad(f'cannot read terminal attributes ({e})',
                 'The driver is in a bad state. Unplug and replug the USB cable.')
            return 1

        # 4. The one that catches a wedged adapter: can we write attributes back?
        try:
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            _ok('port accepts configuration (tcsetattr)')
        except termios.error as e:
            _bad(
                f'the port refuses configuration ({e})',
                'This is the adapter or its driver wedged, not a settings problem -- the OS\n'
                '  cannot configure the port either (`stty -f ' + port + ' 57600` fails the same\n'
                '  way). It is almost always fixed physically:\n'
                '    1. unplug the USB cable from the Mac, wait ~5 seconds, plug it back in\n'
                '    2. if that does not help, power-cycle the roaster, then replug\n'
                '    3. re-run this doctor\n'
                '  Nothing in the bridge or in Artisan can work around this.',
            )
            return 1
    finally:
        os.close(fd)

    # 5. Does the machine actually answer?
    try:
        import asyncio

        from .bridge import Bridge
        from .roaster import SerialLink
        from .safety import Guard

        async def probe() -> dict:
            link = SerialLink(port, 57600, 0.6)
            await link.start()
            try:
                return await Bridge(link, Guard()).probe()
            finally:
                await link.stop()

        result = asyncio.run(probe())
    except Exception as e:  # pylint: disable=broad-except
        _bad(f'probe raised {type(e).__name__}: {e}', 'Unexpected -- report this with the daemon log.')
        return 1

    if not result.get('ok'):
        _bad('the port works but the machine did not answer',
             'The adapter is fine and nothing is wrong with the software. Check that the\n'
             '  roaster itself is powered on and that the cable reaches its control board.')
        return 1

    m = result['machine']
    _ok('machine answered')
    unit = f" {m['unit']}" if m.get('unit_known') else ' (unit unreported)'
    print(f"\n  bean temp     : {m.get('BT')}{unit}")
    print(f"  env temp      : {m.get('ET')}{unit}")
    print(f"  ambient       : {m.get('AT')}{unit}")
    print(f"  heater / fan  : {m.get('heater_pct')}% / {m.get('fan_pct')}%")
    print(f"  drum          : {m.get('drum_pct')}%")
    print(f"  setpoint      : {m.get('setpoint')}")
    if m.get('serial_number') is None:
        print('  serial number : not reported by this machine')
    else:
        print(f"  serial number : {m['serial_number']}")
    if not m.get('unit_known'):
        print('\n  Note: this machine does not report its temperature unit, so the bridge cannot')
        print('  enforce the BT/ET ceilings until Artisan connects and sends TU. Heater')
        print('  increases are refused until then; reducing heat and emergency_stop still work.')
    print('\nall checks passed -- the bridge can talk to this roaster.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
