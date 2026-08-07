"""Links to the roasting machine: a real serial port, or a simulator.

Both links speak the same request/response protocol as the machine, so the
bridge above them does not care which one is in use. Serial framing is
newline-terminated in both directions, matching Artisan's own Kaleido reader.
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
import logging
import math
import time
from abc import ABC, abstractmethod
from typing import Final, TYPE_CHECKING

from . import protocol

if TYPE_CHECKING:
    from .framelog import FrameLog  # pylint: disable=unused-import

_log: Final[logging.Logger] = logging.getLogger(__name__)


class MachineLink(ABC):
    """A request/response channel to something that behaves like the roaster."""

    name: str = 'link'

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def request(self, frame: str, timeout: float, source: str = 'bridge') -> str | None:
        """Send one request frame, return the machine's response line (or None).

        ``source`` records WHO asked -- 'artisan' for a relayed request, 'bridge'
        for one this daemon injected. It exists so a capture can distinguish an
        {[AH 0]} that Artisan sent from one the bridge sent. See framelog.py.
        """

    @property
    @abstractmethod
    def connected(self) -> bool: ...


# ---------------------------------------------------------------------------
# Real hardware
# ---------------------------------------------------------------------------


class SerialLink(MachineLink):
    """Talks to the roaster over a USB serial port using pyserial in a thread.

    Access is serialized by a lock: the machine answers one request at a time,
    and both Artisan's polling and injected commands share this single channel.
    """

    name = 'serial'

    def __init__(self, port: str, baudrate: int = 57600, timeout: float = 0.6,
                 framelog: 'FrameLog | None' = None) -> None:
        self._port_name = port
        self._baudrate = baudrate
        self._timeout = timeout
        self._serial: object | None = None
        self._lock = asyncio.Lock()
        self._framelog = framelog

    @property
    def connected(self) -> bool:
        ser = self._serial
        return ser is not None and bool(getattr(ser, 'is_open', False))

    async def start(self) -> None:
        import serial  # imported lazily so the simulator works without hardware deps

        def _open() -> object:
            return serial.Serial(
                self._port_name,
                baudrate=self._baudrate,
                bytesize=8,
                parity='N',
                stopbits=1,
                timeout=self._timeout,
                write_timeout=self._timeout,
            )

        self._serial = await asyncio.get_running_loop().run_in_executor(None, _open)
        _log.info('serial port %s open at %s baud', self._port_name, self._baudrate)

    async def stop(self) -> None:
        ser = self._serial
        self._serial = None
        if ser is None:
            return

        def _close() -> None:
            try:
                ser.close()  # type: ignore[attr-defined]
            except Exception as e:  # pylint: disable=broad-except
                _log.error('closing serial port: %s', e)

        await asyncio.get_running_loop().run_in_executor(None, _close)
        _log.info('serial port %s closed', self._port_name)

    async def request(self, frame: str, timeout: float, source: str = 'bridge') -> str | None:
        if not self.connected:
            return None
        ser = self._serial
        if self._framelog is not None:
            self._framelog.append('out', source, frame)

        def _exchange() -> str | None:
            ser.reset_input_buffer()  # type: ignore[attr-defined]
            ser.write(frame.encode('utf-8'))  # type: ignore[attr-defined]
            ser.flush()  # type: ignore[attr-defined]
            line = ser.readline()  # type: ignore[attr-defined]
            if not line:
                return None
            return line.decode('utf-8', errors='replace').strip()

        async with self._lock:
            try:
                response = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(None, _exchange), timeout
                )
                if self._framelog is not None:
                    self._framelog.append('in', 'machine', response)
                return response
            except asyncio.TimeoutError:
                _log.warning('serial timeout on %s', frame.strip())
                return None
            except Exception as e:  # pylint: disable=broad-except
                _log.error('serial error on %s: %s', frame.strip(), e)
                return None


# ---------------------------------------------------------------------------
# Simulator
# ---------------------------------------------------------------------------


class SimulatorLink(MachineLink):
    """A crude thermal simulator that answers the same protocol as the machine.

    This exists so the whole path -- Artisan, the bridge, the MCP tools -- can be
    exercised with no hardware powered on and no beans at risk. It is NOT a
    validated model of any real roaster: the constants are plausible, not
    measured, so do not read roast advice out of it.
    """

    name = 'simulator'

    AMBIENT_C: Final[float] = 22.0
    TAU_ET: Final[float] = 8.0     # environmental temp time constant, seconds
    TAU_BT: Final[float] = 42.0    # bean mass time constant, seconds
    HEAT_GAIN: Final[float] = 3.4  # deg C of steady-state ET per heater %
    FAN_LOSS: Final[float] = 1.1   # deg C of steady-state ET lost per fan %

    def __init__(self) -> None:
        # The low 4 bits of sid are the event flag, so an idle sid must have them
        # clear: sid=1 would read as a permanent CHARGE on every single poll.
        self._sid = 0x10
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._last_tick = 0.0
        self._charged = False
        self._pending_event: str | None = None
        self._state: dict[str, float] = {
            'BT': self.AMBIENT_C,
            'ET': self.AMBIENT_C,
            'AT': self.AMBIENT_C,
            'TS': 0.0,
            'HP': 0.0,
            'FC': 0.0,
            'RC': 0.0,
            'AH': 0.0,
            'HS': 0.0,
        }

    @property
    def connected(self) -> bool:
        return self._running

    async def start(self) -> None:
        self._running = True
        self._last_tick = time.monotonic()
        self._task = asyncio.create_task(self._run())
        _log.info('simulator started')

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        _log.info('simulator stopped')

    async def _run(self) -> None:
        while self._running:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            dt = min(now - self._last_tick, 5.0)
            self._last_tick = now
            self._step(dt)

    def _step(self, dt: float) -> None:
        hp = self._state['HP']
        fc = self._state['FC']

        # ET is driven by heater against fan cooling, first order.
        et_target = self.AMBIENT_C + self.HEAT_GAIN * hp - self.FAN_LOSS * fc
        et_target = max(self.AMBIENT_C, et_target)
        self._state['ET'] += (et_target - self._state['ET']) * (1 - math.exp(-dt / self.TAU_ET))

        # BT chases ET with much more lag; airflow couples them a little tighter.
        tau_bt = self.TAU_BT / (0.7 + 0.006 * fc)
        bt = self._state['BT']
        bt += (self._state['ET'] - bt) * (1 - math.exp(-dt / tau_bt))

        # A gentle exotherm through first crack, so the RoR curve is not boring.
        if 196.0 <= bt <= 215.0:
            bt += 0.010 * dt * (215.0 - bt)

        self._state['BT'] = bt
        self._state['HS'] = 1.0 if hp > 0 else 0.0

    # -- simulator-only controls -------------------------------------------

    def charge(self) -> None:
        """Drop room-temperature beans into a preheated drum."""
        self._charged = True
        self._state['BT'] = min(self._state['BT'], 90.0)
        self._pending_event = 'CHARGE'

    def inject_event(self, event: str) -> None:
        self._pending_event = event

    def snapshot(self) -> dict[str, float]:
        return dict(self._state)

    # -- protocol ----------------------------------------------------------

    async def request(self, frame: str, timeout: float, source: str = 'bridge') -> str | None:  # noqa: ARG002
        parsed = protocol.decode_request(frame)
        if parsed is None:
            return None
        tag, value = parsed

        sid = self._sid
        if self._pending_event is not None:
            sid = protocol.sid_with_event(self._sid, self._pending_event)
            self._pending_event = None

        if tag == 'PI':
            return protocol.encode_response(sid, {'SN': 'SIMULATOR'})
        if tag == 'TU':
            return protocol.encode_response(sid, {'TU': value or 'C'})
        if tag == 'SC':
            return protocol.encode_response(sid, {'SC': value or 'AR'})
        if tag == 'CL':
            return protocol.encode_response(sid, {'SN': 'SIMULATOR'})
        if tag == 'RD':
            return protocol.encode_response(sid, dict(self._state))
        if tag == 'EV':
            if value is not None:
                flag = protocol.EVENT_FLAGS.get(int(float(value)))
                if flag:
                    self._pending_event = flag
            return protocol.encode_response(sid, {'EV': value or 0})
        if tag in protocol.WRITABLE and value is not None:
            self._state[tag] = float(value)
            return protocol.encode_response(sid, {tag: self._state[tag]})

        # Unknown tag: acknowledge with bare status, as a tolerant machine would.
        return protocol.encode_response(sid)
