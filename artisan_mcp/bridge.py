"""The bridge: sits between Artisan and the roasting machine.

Artisan is configured to reach its Kaleido device over WebSocket instead of
serial. It connects here as a client; this module relays every frame to the real
machine (or the simulator) and hands the answer back unchanged. Because all
traffic passes through, the bridge gets a free live view of the roast and can
inject its own actuator commands between Artisan's polls.

Injected command responses are deliberately NOT forwarded to Artisan. Artisan
matches responses to the specific variable it is awaiting, and an unsolicited
frame arriving mid-await is needless risk. Artisan picks up the new heater/fan
value on its next ``RD`` poll a fraction of a second later anyway.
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
import time
from collections import deque
from typing import Any, Final

from . import protocol
from .roaster import MachineLink
from .safety import Guard
from .slide import PlanSlide

_log: Final[logging.Logger] = logging.getLogger(__name__)

# Vars worth remembering from every machine response.
_TRACKED: Final[tuple[str, ...]] = ('BT', 'ET', 'AT', 'TS', 'HP', 'FC', 'RC', 'AH', 'HS', 'CS', 'SN', 'TU')


COOL_AUTO_OFF_S: Final[float] = 300.0


def to_celsius(value: float, unit: str) -> float:
    return (value - 32.0) * 5.0 / 9.0 if unit == 'F' else value


class Bridge:
    """Relay + state cache + command injector."""

    def __init__(self, link: MachineLink, guard: Guard, host: str = '127.0.0.1',
                 port: int = 8765, path: str = 'ws') -> None:
        self.link = link
        self.guard = guard
        self.host = host
        self.port = port
        self.path = path

        self.state: dict[str, Any] = {}
        # The machine will not report its temperature unit: a bare {[TU]} read comes
        # back as a bare status frame. The unit is only knowable from the TU frame
        # Artisan sends when it connects, so until then it is genuinely unknown and
        # must not be guessed -- the temperature ceilings depend on it.
        self.unit: str | None = None
        self._default_data_stream = 'A0'  # matches KaleidoPort._default_data_stream
        self.started_at = time.time()

        self._artisan_connected = False
        self._artisan_seen_at = 0.0
        self._frames_relayed = 0
        self._injected = 0
        self.heating_switch: dict[str, Any] | None = None   # last HS Artisan sent
        self.last_stop: dict[str, Any] | None = None        # last emergency_stop, and what it overrode
        # Cooling-tray auto-off. Owner, Dec 19, 2026: after every DROP the tray gets
        # about 5 minutes of cooling, then it is switched off -- mid-roast or not.
        # DROP (Artisan's EV 8) or the tray reported/turned on starts the clock.
        self.cool_auto_off_s: float = COOL_AUTO_OFF_S
        self._cool_started: float | None = None
        self.last_cool_off: dict[str, Any] | None = None
        self._cool_task: Any = None
        self._server: Any = None

        # (monotonic_time, BT, ET) samples for rate-of-rise, ~10 min at 1Hz.
        self._history: deque[tuple[float, float, float]] = deque(maxlen=600)

        # Roast event log, and an event flag queued for the next relayed response.
        self.events: list[dict[str, Any]] = []
        self._pending_mark: str | None = None
        self._last_event_flag: str | None = None

        # Artisan's followed-curve targets, and how far the plan is slid later.
        self.slide = PlanSlide()

    # ---- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        from websockets.asyncio.server import serve

        await self.link.start()
        self._server = await serve(self._handle_artisan, self.host, self.port)
        self._cool_task = asyncio.create_task(self._cooling_watch())
        _log.info('bridge listening on ws://%s:%s/%s -> %s', self.host, self.port, self.path, self.link.name)

    async def stop(self) -> None:
        if self._cool_task is not None:
            self._cool_task.cancel()
            self._cool_task = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        await self.link.stop()

    # ---- Artisan side -----------------------------------------------------

    async def _handle_artisan(self, websocket: Any) -> None:
        peer_path = getattr(getattr(websocket, 'request', None), 'path', '/')
        _log.info('Artisan connected on %s', peer_path)
        self._artisan_connected = True
        if self.slide.delay:
            self.guard.audit('slide_reset', {'reason': 'Artisan reconnected', 'delay_s': self.slide.delay})
        self.slide.reset()          # a new connection is a new roast as far as the plan goes
        try:
            async for message in websocket:
                self._artisan_seen_at = time.time()
                frame = message if isinstance(message, str) else message.decode('utf-8', 'replace')
                response = await self._relay(frame)
                if response is not None:
                    await websocket.send(response)
        except Exception as e:  # pylint: disable=broad-except
            _log.info('Artisan connection ended: %s', e)
        finally:
            self._artisan_connected = False
            _log.info('Artisan disconnected')

    async def _relay(self, frame: str) -> str | None:
        """Pass one Artisan request to the machine and return its answer."""
        parsed = protocol.decode_request(frame)
        if parsed is not None:
            tag, value = parsed
            if tag == 'TU' and value in ('C', 'F'):
                self.unit = value
            if tag == 'HS' and value is not None:
                self.heating_switch = {'value': value, 'at': time.time()}
            self._cooling_note(tag, value)
            # Artisan drove the actuator itself (slider, button, its own PID).
            if tag in protocol.WRITABLE and value is not None:
                self.guard.audit('artisan_write', {'var': tag, 'value': value})
            if tag == 'TS' and value is not None:
                try:
                    wanted = float(value)
                except ValueError:
                    wanted = None
                if wanted is not None:
                    now = time.time()
                    self.slide.record(now, wanted)
                    sent = self.slide.target(now, wanted)
                    if sent != wanted:
                        frame = protocol.encode_request('TS', round(sent, 1))

        response = await self.link.request(frame, timeout=1.2, source='artisan')
        self._frames_relayed += 1
        if response is None:
            return None

        self._ingest(response)
        return self._apply_pending_mark(response)

    def _apply_pending_mark(self, response: str) -> str:
        """Stamp a queued roast event into the sid Artisan is about to read."""
        if self._pending_mark is None:
            return response
        decoded = protocol.decode_response(response)
        if decoded is None:
            return response
        event = self._pending_mark
        self._pending_mark = None
        sid = protocol.sid_with_event(int(decoded.pop('sid')), event)
        self.guard.audit('mark_event_delivered', {'event': event})
        return protocol.encode_response(sid, decoded)

    # ---- state ------------------------------------------------------------

    def _ingest(self, response: str) -> None:
        decoded = protocol.decode_response(response)
        if decoded is None:
            return

        sid = decoded.get('sid')
        if isinstance(sid, int):
            self.state['sid'] = sid
            flag = protocol.event_flag(sid)
            if flag is not None and flag != self._last_event_flag:
                self._last_event_flag = flag
                self.events.append({'event': flag, 'ts': time.time(), 'source': 'machine'})
                _log.info('machine reported event %s', flag)
            elif flag is None:
                self._last_event_flag = None

        for var in _TRACKED:
            if var in decoded:
                self.state[var] = decoded[var]
        if 'CS' in decoded:
            self._cooling_note('CS', str(decoded['CS']))
        if 'EV' in decoded:
            self._cooling_note('EV', str(decoded['EV']))
        if 'TU' in decoded and decoded['TU'] in ('C', 'F'):
            self.unit = str(decoded['TU'])

        bt, et = self.state.get('BT'), self.state.get('ET')
        if isinstance(bt, (int, float)) and isinstance(et, (int, float)) and bt > 0:
            self._history.append((time.monotonic(), float(bt), float(et)))

    def ror(self, window: float = 30.0) -> float | None:
        """Bean temperature rate of rise, degrees per minute over ``window`` seconds."""
        if len(self._history) < 2:
            return None
        now = self._history[-1][0]
        oldest = next((s for s in self._history if now - s[0] <= window), None)
        if oldest is None or now - oldest[0] < 5.0:
            return None
        span = now - oldest[0]
        return (self._history[-1][1] - oldest[1]) / span * 60.0

    def celsius_state(self) -> dict[str, Any]:
        """State with temperatures normalized to Celsius for limit checks.

        Carries ``_unit_known`` so the guard can refuse to add heat rather than
        evaluate a Celsius ceiling against a number that might be Fahrenheit.
        """
        out = dict(self.state)
        out['_unit_known'] = self.unit is not None
        if self.unit is not None:
            for var in ('BT', 'ET', 'AT', 'TS'):
                v = out.get(var)
                if isinstance(v, (int, float)):
                    out[var] = to_celsius(float(v), self.unit)
        return out

    # ---- control ----------------------------------------------------------

    async def write(self, var: str, value: float) -> dict[str, Any]:
        """Guard-checked actuator write, injected between Artisan's polls."""
        # The guard's ranges and ceilings are in Celsius. TS is a temperature in the
        # machine's own unit, so convert it before checking -- otherwise a Fahrenheit
        # machine has every setpoint above 300 F refused as "outside 0..300" (hit on
        # Nov 29, 2026, asking for 337 F). The frame still carries the original value.
        checked = to_celsius(float(value), self.unit) if var == 'TS' and self.unit else value
        decision = self.guard.check(var, checked, self.celsius_state())
        if not decision.allowed:
            self.guard.audit('write_refused', {'var': var, 'value': value, 'reason': decision.reason})
            return {'ok': False, 'error': decision.reason, 'var': var, 'requested': value}

        frame = protocol.encode_request(var, value)
        response = await self.link.request(frame, timeout=1.2, source='bridge')
        self._injected += 1
        if response is None:
            self.guard.audit('write_no_response', {'var': var, 'value': value})
            return {'ok': False, 'error': 'machine did not answer the write; state unchanged as far as we know',
                    'var': var, 'requested': value}

        self._ingest(response)
        self.guard.audit('write', {'var': var, 'value': value, 'response': response})
        return {'ok': True, 'var': var, 'requested': value, 'confirmed': self.state.get(var)}

    async def probe(self) -> dict[str, Any]:
        """Read the machine directly, without Artisan connected. Read-only.

        Sends only ``PI`` (ping) and ``RD`` (read data). Deliberately does not send
        ``TU`` or ``SC AR``: those change machine configuration and arm its start
        guard, which is Artisan's job during its own handshake, not a probe's.
        """
        frames: dict[str, str | None] = {}
        for tag, value in (('PI', None), ('RD', self._default_data_stream)):
            response = await self.link.request(protocol.encode_request(tag, value), timeout=2.5, source='bridge')
            frames[tag] = response
            if response is not None:
                self._ingest(response)
        answered = [t for t, r in frames.items() if r]
        result: dict[str, Any] = {
            'ok': bool(answered),
            'answered': answered,
            'raw_frames': frames,
            'machine': self.status()['machine'],
        }
        if answered and self.unit is None:
            result['unit_note'] = (
                'temperatures are in the unit the machine is configured for, which it will not '
                'report -- treat them as unlabelled until Artisan connects and sends TU.'
            )
        if not answered:
            result['error'] = (
                'the machine did not answer. Check that the roaster is powered on, that the '
                'USB cable is connected, and that no other program (including Artisan) holds '
                'the serial port.'
            )
        self.guard.audit('probe', {'answered': answered})
        return result

    async def emergency_stop(self) -> dict[str, Any]:
        """Heater to zero, fan wide open. Bypasses arming; always permitted."""
        # What the stop is about to override. Nothing restores these by itself: on
        # Nov 29, 2026 the fan sat at 100 % for 32 minutes after a stop and the beans
        # fell behind the curve. Whoever hands the heat back puts the fan back from here.
        before = {k: self.state.get(k) for k in ('AH', 'HP', 'FC', 'TS')}
        self.guard.audit('emergency_stop', {'before': before})
        results = []
        for var, value in (('AH', 0), ('HP', 0), ('FC', 100)):
            frame = protocol.encode_request(var, value)
            response = await self.link.request(frame, timeout=2.0, source='bridge')
            if response is not None:
                self._ingest(response)
            results.append({'var': var, 'value': value, 'acknowledged': response is not None})
        ok = all(r['acknowledged'] for r in results)
        self.last_stop = {'at': time.time(), 'before': before, 'ok': ok}
        return {'ok': ok, 'actions': results, 'before': before,
                'note': ('Heater off and fan open. Acknowledged is not observed -- verify on the machine '
                         'panel. The fan STAYS at 100 % until someone sets it back; it was '
                         f'{before.get("FC")} % before the stop.')}

    # ---- cooling tray -----------------------------------------------------

    def _cooling_note(self, tag: str, value: str | None) -> None:
        """Start or clear the cooling-tray clock from a frame either side sent."""
        if value is None:
            return
        v = str(value).strip()
        if (tag == 'EV' and v == '8') or (tag == 'CS' and v == '1'):
            if self._cool_started is None:
                self._cool_started = time.time()
                _log.info('cooling tray clock started (%s %s); off in %.0f s', tag, v, self.cool_auto_off_s)
        elif (tag == 'CS' and v == '0') or (tag == 'EV' and v == '9'):
            self._cool_started = None

    def cooling_due(self, now: float | None = None) -> bool:
        if self._cool_started is None:
            return False
        return (now if now is not None else time.time()) - self._cool_started >= self.cool_auto_off_s

    async def cooling_off(self, reason: str = 'auto') -> dict[str, Any]:
        """Switch the cooling tray off. Bypasses arming: it removes no safety margin
        (no heat involved), like emergency_stop. The drum fan is turned off too, but
        only when the burner is idle (AH 0, HP 0) -- mid-roast, FC is the roast's air."""
        started = self._cool_started
        actions = []
        for var, value in (('CS', 0), ('FC', 0)):
            if var == 'FC' and (self.state.get('AH') == 1 or (self.state.get('HP') or 0) > 0):
                continue
            response = await self.link.request(protocol.encode_request(var, value), timeout=2.0, source='bridge')
            if response is not None:
                self._ingest(response)
            actions.append({'var': var, 'value': value, 'acknowledged': response is not None})
        self._cool_started = None
        ok = bool(actions) and all(a['acknowledged'] for a in actions)
        self.last_cool_off = {'at': time.time(), 'reason': reason, 'ok': ok, 'actions': actions,
                              'cooled_s': round(time.time() - started, 1) if started else None}
        self.guard.audit('cooling_off', self.last_cool_off)
        return {'ok': ok, 'actions': actions,
                'note': 'Cooling tray off. Acknowledged is not observed -- check the tray on the machine.'}

    async def _cooling_watch(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                if self.cooling_due():
                    await self.cooling_off('auto: %.0f s after DROP' % self.cool_auto_off_s)
            except Exception:  # pragma: no cover - keep the watcher alive
                _log.exception('cooling watcher')

    def slide_to_bean_temp(self) -> dict[str, Any]:
        """Slide Artisan's followed curve later so its target is the beans' temperature now.
        Gated like a write: it changes what the machine is told to aim for."""
        if not self.guard.armed:
            return {'ok': False, 'error': 'not armed: sliding the plan changes the machine target'}
        bt = self.state.get('BT')
        if not isinstance(bt, (int, float)):
            return {'ok': False, 'error': 'no bean temperature from the machine yet'}
        result = self.slide.slide_to(time.time(), float(bt))
        self.guard.audit('slide', result)
        return result

    def slide_clear(self) -> dict[str, Any]:
        before = self.slide.delay
        self.slide.delay = 0.0
        self.slide.hold = None
        self.guard.audit('slide_clear', {'previous_delay_s': before})
        return {'ok': True, 'previous_delay_s': round(before, 1)}

    def mark_event(self, event: str) -> dict[str, Any]:
        """Queue a roast event for Artisan to pick up on its next poll.

        Artisan only acts on these if the matching Kaleido event flag is enabled
        under Config > Device > Kaleido; they are off by default.
        """
        sid = self.state.get('sid')
        base = int(sid) if isinstance(sid, int) else 0x10
        protocol.sid_with_event(base, event)  # validates the name
        self._pending_mark = event
        self.events.append({'event': event, 'ts': time.time(), 'source': 'bridge'})
        return {'ok': True, 'event': event, 'queued': True,
                'caveat': 'Artisan ignores this unless the Kaleido event flag for it is enabled in '
                          'Config > Device > Kaleido (all off by default).'}

    def status(self) -> dict[str, Any]:
        ror = self.ror()
        return {
            'link': {
                'kind': self.link.name,
                'connected': self.link.connected,
                'endpoint': f'ws://{self.host}:{self.port}/{self.path}',
            },
            'slide': {'delay_s': round(self.slide.delay, 1), 'holding_at': self.slide.hold,
                      'note': 'Artisan\'s screen does not show this slide'},
            'artisan': {
                'connected': self._artisan_connected,
                'last_frame_age_s': round(time.time() - self._artisan_seen_at, 1) if self._artisan_seen_at else None,
                'frames_relayed': self._frames_relayed,
            },
            'machine': {
                'unit': self.unit or 'unknown',
                'unit_known': self.unit is not None,
                'BT': self.state.get('BT'),
                'ET': self.state.get('ET'),
                'AT': self.state.get('AT'),
                'heater_pct': self.state.get('HP'),
                'fan_pct': self.state.get('FC'),
                'drum_pct': self.state.get('RC'),
                'setpoint': self.state.get('TS'),
                'machine_pid_on': self.state.get('AH'),
                'serial_number': self.state.get('SN'),
                'ror_per_min': round(ror, 1) if ror is not None else None,
                # The machine never reports HS, so this is only what Artisan last SENT
                # (its START/STOP HEATING button). On Nov 29, 2026, after HS 0 a manual
                # heater % did not heat; trust ET rising, not heater_pct.
                'heating_switch_last_sent': (
                    {'value': self.heating_switch['value'],
                     'age_s': round(time.time() - self.heating_switch['at'], 1)}
                    if self.heating_switch else None),
                'cooling_tray_last': self.state.get('CS'),
                'cooling_off_in_s': (round(self.cool_auto_off_s - (time.time() - self._cool_started))
                                     if self._cool_started else None),
                'last_cooling_off': self.last_cool_off,
            },
            'last_emergency_stop': (
                {**self.last_stop, 'age_s': round(time.time() - self.last_stop['at'], 1)}
                if self.last_stop else None),
            'safety': self.guard.describe(),
            'frame_capture': (self.link._framelog.stats()  # noqa: SLF001
                              if getattr(self.link, '_framelog', None) is not None
                              else {'enabled': False, 'note': 'no capture on this link'}),
            'events': self.events[-12:],
            'writes_injected': self._injected,
            'uptime_s': round(time.time() - self.started_at, 1),
        }
