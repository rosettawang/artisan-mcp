"""MCP server exposing the roaster bridge as tools.

This process is a thin client. All machine state and every safety decision live
in the daemon (``artisan_mcp.daemon``), which outlives this server so that
restarting Claude never drops Artisan's device connection mid-roast.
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

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Final

from mcp.server import MCPServer

SOCKET_PATH: Final[Path] = Path(os.path.expanduser('~/.artisan-mcp/control.sock'))

START_HINT: Final[str] = (
    'The bridge daemon is not running. Start it in a terminal:\n'
    '  simulator (no hardware, safe):  ~/Documents/artisan-mcp/bridge --simulate\n'
    '  real roaster:                   ~/Documents/artisan-mcp/bridge\n'
    'Artisan must also be set to Kaleido over network: Config > Device > Kaleido, '
    'host 127.0.0.1, port 8765.'
)

INSTRUCTIONS: Final[str] = """\
Controls a Kaleido coffee roaster through a bridge that sits between Artisan and
the machine. Artisan keeps recording the roast normally; these tools read the
live state and drive the heater, fan and drum.

Operating rules:
- Read `roast_status` before and after every change. Never write blind.
- Writes are refused unless `roast_arm` has been called. Arming is per-roast and
  expires; that is intentional.
- The heater/fan/drum limits in `roast_status.safety.limits` are hard. A refusal
  is a correct answer, not an obstacle to work around.
- A roast is physical and unattended heat is dangerous. Never drive a roast the
  operator is not watching, and stop and report if the machine stops answering.
- Temperatures come back in the machine's own unit (see `machine.unit`).
"""

server = MCPServer(
    name='artisan-roaster',
    title='Artisan Roaster Control',
    version='0.1.0',
    instructions=INSTRUCTIONS,
)


async def _call(op: str, **fields: Any) -> dict[str, Any]:
    """Send one JSON-lines request to the daemon."""
    if not SOCKET_PATH.exists():
        return {'ok': False, 'error': 'bridge daemon not running', 'how_to_fix': START_HINT}
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(SOCKET_PATH)), timeout=3.0
        )
    except (ConnectionRefusedError, FileNotFoundError, OSError):
        return {'ok': False, 'error': 'bridge daemon socket is stale or unreachable', 'how_to_fix': START_HINT}
    except asyncio.TimeoutError:
        return {'ok': False, 'error': 'timed out connecting to the bridge daemon'}

    try:
        writer.write((json.dumps({'op': op, **fields}) + '\n').encode('utf-8'))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=8.0)
        if not line:
            return {'ok': False, 'error': 'bridge daemon closed the connection without answering'}
        return json.loads(line)
    except asyncio.TimeoutError:
        return {'ok': False, 'error': f'bridge daemon did not answer {op!r} within 8s'}
    except json.JSONDecodeError as e:
        return {'ok': False, 'error': f'malformed reply from daemon: {e}'}
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionResetError, BrokenPipeError):
            pass


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@server.tool()
async def roast_status() -> dict[str, Any]:
    """Live roaster and bridge state: temperatures, rate of rise, heater/fan/drum
    settings, whether Artisan is connected, arm state and the active safety limits.

    Call this before and after every change.
    """
    return await _call('status')


# ---------------------------------------------------------------------------
# Arming
# ---------------------------------------------------------------------------


@server.tool()
async def roaster_probe() -> dict[str, Any]:
    """Read the machine directly, without Artisan connected. Read-only and needs no
    arming: sends only a ping and a data read.

    Use this to confirm the roaster is powered on and answering before a roast, or
    to diagnose a bridge that shows no temperatures.
    """
    return await _call('probe')


@server.tool()
async def roast_arm(minutes: float = 15.0, note: str = '') -> dict[str, Any]:
    """Permit actuator writes for a limited window.

    Every heater/fan/drum write is refused while disarmed. Ask the operator
    before arming, and keep the window close to the length of the roast.

    Args:
        minutes: How long writes stay permitted. Capped by limits.max_arm_minutes.
        note: Why control was armed, recorded in the audit log.
    """
    return await _call('arm', minutes=minutes, note=note)


@server.tool()
async def roast_disarm() -> dict[str, Any]:
    """Refuse all further actuator writes. Does not change the machine: the
    heater, fan and drum stay where they are, as they would with a physical dial.
    Use `emergency_stop` to actually cut heat.
    """
    return await _call('disarm')


# ---------------------------------------------------------------------------
# Driving
# ---------------------------------------------------------------------------


@server.tool()
async def set_heater(percent: float) -> dict[str, Any]:
    """Set heater power in percent.

    Refused when disarmed, above limits.heater_max, when the step up is larger
    than limits.heater_max_step, when airflow is below the interlock floor, or
    when bean/environmental temperature is at the configured ceiling.

    Args:
        percent: Target heater power, 0-100 before limits are applied.
    """
    return await _call('write', var='HP', value=percent)


@server.tool()
async def set_fan(percent: float) -> dict[str, Any]:
    """Set fan (airflow) speed in percent.

    Cannot be dropped below the airflow interlock floor while the heater is up;
    reduce the heater first.

    Args:
        percent: Target fan speed, 0-100.
    """
    return await _call('write', var='FC', value=percent)


@server.tool()
async def set_drum(percent: float) -> dict[str, Any]:
    """Set drum rotation speed in percent.

    Args:
        percent: Target drum speed, 0-100.
    """
    return await _call('write', var='RC', value=percent)


@server.tool()
async def set_machine_pid(enabled: bool, setpoint: float | None = None) -> dict[str, Any]:
    """Turn the roaster's own PID (auto-heating) on or off, and optionally set its
    target temperature. With PID on, the machine controls the heater itself and
    `set_heater` will fight it.

    Args:
        enabled: True to hand heater control to the machine's PID.
        setpoint: Target temperature in the machine's unit. Only sent when given.
    """
    if setpoint is not None:
        result = await _call('write', var='TS', value=setpoint)
        if not result.get('ok'):
            return result
    return await _call('write', var='AH', value=1 if enabled else 0)


@server.tool()
async def emergency_stop() -> dict[str, Any]:
    """Cut the heater to 0, open the fan to 100 and disable the machine PID.

    Works even while disarmed. Confirm the result on the machine's own panel --
    a software acknowledgement is not proof the heat is off.
    """
    return await _call('emergency_stop')


@server.tool()
async def set_cooling(on: bool) -> dict[str, Any]:
    """Switch the cooling tray (where the beans go after DROP) on or off.

    Off works even while disarmed and also stops the drum fan when the burner
    is idle. On needs arming. The bridge switches the tray off by itself 5 min
    after every DROP (owner rule, Dec 19, 2026).
    """
    if on:
        return await _call('write', var='CS', value=1)
    return await _call('cooling_off')


# ---------------------------------------------------------------------------
# Roast events
# ---------------------------------------------------------------------------


@server.tool()
async def mark_roast_event(event: str) -> dict[str, Any]:
    """Ask Artisan to mark a roast milestone on the profile.

    Artisan only honours these if the matching Kaleido event flag is enabled
    under Config > Device > Kaleido; they ship disabled. When they are off the
    event is still recorded in the bridge's own event log.

    Args:
        event: One of CHARGE, TP, DRY_END, FC_START, FC_END, SC_START, SC_END,
            DROP, COOL.
    """
    return await _call('mark_event', event=event.strip().upper())


@server.tool()
async def simulator_charge() -> dict[str, Any]:
    """Simulate dropping beans into the drum. Only works against the simulator;
    use it to exercise a roast end to end without hardware.
    """
    return await _call('sim_charge')


def main() -> None:
    server.run()


if __name__ == '__main__':
    main()
