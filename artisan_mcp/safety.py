"""Safety interlocks for roaster actuator writes.

Every write from the MCP layer passes through :meth:`Guard.check`. Reads are
never gated. The rules are deliberately boring and mechanical -- they are here
to stop a plainly bad command (heat with no airflow, a 0->100 slam, heating a
scorching bean mass) reaching a machine full of hot coffee, not to be clever.

Design note on expiry: when an arm window lapses the bridge does NOT change the
machine. A roaster left at the last commanded setting behaves the way a roaster
with a physical dial behaves, and the operator plus Artisan plus the machine's
own panel are all still in the loop. Set ``on_expiry='idle'`` in the config to
cut heat and open the fan instead.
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

import json
import logging
import os
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Final, Literal

from . import protocol

_log: Final[logging.Logger] = logging.getLogger(__name__)


@dataclass
class Limits:
    """Hard bounds enforced on every actuator write."""

    heater_max: int = 85
    """Highest heater % the bridge will ever command."""

    heater_max_step: int = 25
    """Largest single heater change, in percentage points."""

    fan_min: int = 15
    """Fan % floor whenever the heater is above ``fan_interlock_heater``."""

    fan_interlock_heater: int = 20
    """Heater % above which ``fan_min`` is enforced."""

    drum_min: int = 10
    """Drum % floor whenever the heater is on at all."""

    bt_ceiling_c: float = 250.0
    """Bean temperature above which heater increases are refused."""

    et_ceiling_c: float = 300.0
    """Environmental temperature above which heater increases are refused."""

    max_arm_minutes: float = 45.0
    """Longest arm window that can be requested."""

    on_expiry: Literal['hold', 'idle'] = 'hold'
    """What happens to the machine when an arm window lapses."""


@dataclass
class Decision:
    allowed: bool
    reason: str = ''
    clamped_from: float | None = None


@dataclass
class Guard:
    limits: Limits = field(default_factory=Limits)
    audit_path: Path | None = None

    _armed_until: float = 0.0
    _armed_note: str = ''

    # ---- arming -----------------------------------------------------------

    @property
    def armed(self) -> bool:
        return time.time() < self._armed_until

    @property
    def arm_seconds_left(self) -> float:
        return max(0.0, self._armed_until - time.time())

    def arm(self, minutes: float, note: str = '') -> Decision:
        if minutes <= 0:
            return Decision(False, 'arm duration must be positive')
        capped = min(minutes, self.limits.max_arm_minutes)
        self._armed_until = time.time() + capped * 60
        self._armed_note = note
        self.audit('arm', {'minutes': capped, 'requested': minutes, 'note': note})
        reason = ''
        if capped < minutes:
            reason = f'capped to limits.max_arm_minutes ({self.limits.max_arm_minutes:g} min)'
        return Decision(True, reason)

    def disarm(self) -> None:
        was = self.armed
        self._armed_until = 0.0
        self._armed_note = ''
        self.audit('disarm', {'was_armed': was})

    # ---- write gating -----------------------------------------------------

    def check(self, var: str, value: float, state: dict[str, object]) -> Decision:
        """Validate a single actuator write against the current machine state.

        ``state`` is the bridge's cached view of the machine (BT/ET/HP/FC/RC...).
        """
        if var not in protocol.WRITABLE:
            return Decision(False, f'{var} is not a writable actuator; writable: {sorted(protocol.WRITABLE)}')

        if not self.armed:
            return Decision(False, 'control is disarmed -- call roaster_arm first')

        if var == 'TS' and not state.get('_unit_known'):
            return Decision(
                False,
                'the machine\'s temperature unit is not known yet, so a setpoint cannot be '
                'checked (is 300 Celsius or Fahrenheit?). Connect Artisan first; it sends TU.',
            )

        lo, hi = protocol.WRITABLE[var]
        if not lo <= value <= hi:
            return Decision(False, f'{var}={value:g} is outside the protocol range {lo:g}..{hi:g}')

        bt = _as_float(state.get('BT'))
        et = _as_float(state.get('ET'))
        hp = _as_float(state.get('HP')) or 0.0
        fc = _as_float(state.get('FC')) or 0.0

        if var == 'HP':
            step_up = value - hp > 0
            if step_up and not state.get('_unit_known'):
                return Decision(
                    False,
                    'the machine\'s temperature unit is not known yet, so the BT/ET ceilings '
                    'cannot be enforced. The unit is only learned from the TU frame Artisan '
                    'sends on connect (the machine will not report it). Connect Artisan first. '
                    'Reducing heat and emergency_stop still work.',
                )
            if value > self.limits.heater_max:
                return Decision(False, f'heater {value:g}% exceeds limits.heater_max ({self.limits.heater_max}%)')
            step = value - hp
            if step > self.limits.heater_max_step:
                return Decision(
                    False,
                    f'heater jump of +{step:g} points exceeds limits.heater_max_step '
                    f'({self.limits.heater_max_step}); step up gradually',
                )
            if value > self.limits.fan_interlock_heater and fc < self.limits.fan_min:
                return Decision(
                    False,
                    f'airflow interlock: fan is {fc:g}% but heater >{self.limits.fan_interlock_heater}% '
                    f'requires fan >={self.limits.fan_min}%. Raise the fan first.',
                )
            if step > 0 and bt is not None and bt >= self.limits.bt_ceiling_c:
                return Decision(False, f'BT {bt:g}C is at or above limits.bt_ceiling_c ({self.limits.bt_ceiling_c:g}C); refusing to add heat')
            if step > 0 and et is not None and et >= self.limits.et_ceiling_c:
                return Decision(False, f'ET {et:g}C is at or above limits.et_ceiling_c ({self.limits.et_ceiling_c:g}C); refusing to add heat')

        if var == 'TS' and value > self.limits.bt_ceiling_c:
            return Decision(False, f'setpoint {value:.1f}C is above limits.bt_ceiling_c '
                                   f'({self.limits.bt_ceiling_c:g}C); the machine PID would heat past it')

        if var == 'FC' and value < self.limits.fan_min and hp > self.limits.fan_interlock_heater:
            return Decision(
                False,
                f'airflow interlock: cannot drop fan to {value:g}% while heater is {hp:g}%. '
                f'Reduce the heater to <={self.limits.fan_interlock_heater}% first.',
            )

        if var == 'RC' and value < self.limits.drum_min and hp > 0:
            return Decision(
                False,
                f'cannot drop drum to {value:g}% while the heater is on ({hp:g}%); '
                f'limits.drum_min is {self.limits.drum_min}%',
            )

        return Decision(True)

    # ---- audit ------------------------------------------------------------

    def audit(self, kind: str, detail: dict[str, object]) -> None:
        record = {'ts': time.time(), 'iso': time.strftime('%Y-%m-%dT%H:%M:%S'), 'kind': kind, **detail}
        _log.info('%s %s', kind, detail)
        if self.audit_path is None:
            return
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(record) + '\n')
        except OSError as e:
            _log.error('could not write audit log: %s', e)

    def describe(self) -> dict[str, object]:
        return {
            'armed': self.armed,
            'arm_seconds_left': round(self.arm_seconds_left, 1),
            'arm_note': self._armed_note,
            'limits': asdict(self.limits),
        }


def _as_float(v: object) -> float | None:
    if isinstance(v, (int, float)):
        return float(v)
    return None


def load_limits(path: Path | None = None) -> Limits:
    """Read limits from JSON, falling back to defaults for absent keys."""
    path = path or Path(os.path.expanduser('~/.artisan-mcp/limits.json'))
    if not path.exists():
        return Limits()
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as e:
        _log.error('could not read %s (%s); using default limits', path, e)
        return Limits()
    known = {f for f in Limits.__dataclass_fields__}
    unknown = set(raw) - known
    if unknown:
        _log.warning('ignoring unknown limit keys in %s: %s', path, sorted(unknown))
    return Limits(**{k: v for k, v in raw.items() if k in known})
