"""Kaleido wire protocol codec.

Derived from artisanlib/kaleido.py in the Artisan source tree (v4.2.x).

Requests  (controller -> machine):  ``{[TAG]}\\n``  or  ``{[TAG VALUE]}\\n``
Responses (machine -> controller):  ``{<sid>[,<var>:<value>]*}``

``sid`` is the device status. Its low 4 bits carry a roast event flag:
1=CHARGE 2=TP 3=DRY END 4=FC START 5=FC END 6=SC START 7=SC END 8=DROP 9=COOL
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

import re
from typing import Final

# Vars carrying integers, strings; everything else is a float.
INT_VARS: Final[frozenset[str]] = frozenset({'sid', 'HP', 'FC', 'RC', 'AH', 'HS', 'EV', 'CS'})
STR_VARS: Final[frozenset[str]] = frozenset({'TU', 'SC', 'CL', 'SN'})

# Human-readable meaning of each var, used by the MCP layer when reporting state.
VAR_MEANING: Final[dict[str, str]] = {
    'sid': 'device status (low 4 bits = event flag)',
    'TU': 'temperature unit (C or F)',
    'BT': 'bean temperature',
    'ET': 'environmental temperature',
    'AT': 'ambient temperature',
    'TS': 'target temperature (PID setpoint)',
    'HP': 'heater power %',
    'FC': 'fan speed %',
    'RC': 'drum speed %',
    'AH': 'auto heating / machine PID (0=off 1=on)',
    'HS': 'heating active (0=off 1=on)',
    'EV': 'event flag',
    'SN': 'serial number',
}

EVENT_FLAGS: Final[dict[int, str]] = {
    1: 'CHARGE',
    2: 'TP',
    3: 'DRY_END',
    4: 'FC_START',
    5: 'FC_END',
    6: 'SC_START',
    7: 'SC_END',
    8: 'DROP',
    9: 'COOL',
}

# The actuator vars this bridge is willing to write, with their valid ranges.
WRITABLE: Final[dict[str, tuple[float, float]]] = {
    'HP': (0, 100),    # heater power %
    'FC': (0, 100),    # fan speed %
    'RC': (0, 100),    # drum speed %
    'TS': (0, 300),    # PID setpoint, in CELSIUS -- Bridge.write converts before checking
    'AH': (0, 1),      # machine PID on/off
    'CS': (0, 1),      # cooling tray (stirrer + fan for beans after DROP) on/off
}

_REQUEST_RE: Final[re.Pattern[str]] = re.compile(r'\{\[([A-Za-z_]+)(?:\s+([^\]]*))?\]\}')


def is_int_var(var: str) -> bool:
    return var in INT_VARS


def is_str_var(var: str) -> bool:
    return var in STR_VARS


def encode_request(tag: str, value: str | float | None = None) -> str:
    """Build a request frame. Mirrors KaleidoPort.create_msg()."""
    if value is None:
        return f'{{[{tag}]}}\n'
    encoded = str(value)
    if not is_str_var(tag):
        try:
            if is_int_var(tag):
                encoded = f'{float(value):.0f}'
            else:
                encoded = f'{float(value):.1f}'.rstrip('0').rstrip('.')
        except (TypeError, ValueError):
            # Values like 'AR', 'UP', 'DW' pass through untouched.
            pass
    return f'{{[{tag} {encoded}]}}\n'


def decode_request(frame: str) -> tuple[str, str | None] | None:
    """Parse a request frame into (tag, value). Returns None if it isn't one."""
    m = _REQUEST_RE.fullmatch(frame.strip())
    if m is None:
        return None
    tag, value = m.group(1), m.group(2)
    return tag, (value.strip() if value is not None else None)


def coerce(var: str, value: str) -> str | int | float:
    """Convert a wire value to the type Artisan uses for that var."""
    if is_int_var(var):
        return int(round(float(value)))
    if is_str_var(var):
        return value
    try:
        return float(value)
    except ValueError:
        return value


def encode_response(sid: int, values: dict[str, str | int | float] | None = None) -> str:
    """Build a machine response frame."""
    parts = [str(int(sid))]
    for var, val in (values or {}).items():
        if is_int_var(var):
            parts.append(f'{var}:{int(round(float(val)))}')
        elif is_str_var(var):
            parts.append(f'{var}:{val}')
        else:
            parts.append(f'{var}:{float(val):.1f}')
    return '{' + ','.join(parts) + '}'


def decode_response(message: str) -> dict[str, str | int | float] | None:
    """Parse a machine response into a var->value dict including 'sid'.

    Mirrors KaleidoPort.process_message(): unparseable frames yield None.
    """
    message = message.strip()
    if len(message) <= 2 or not message.startswith('{') or not message.endswith('}'):
        return None
    elems = message[1:-1].split(',')
    try:
        state: dict[str, str | int | float] = {'sid': int(round(float(elems[0])))}
    except ValueError:
        return None
    for el in elems[1:]:
        var, _, raw = el.partition(':')
        if not _:
            continue
        state[var] = coerce(var, raw)
    return state


def event_flag(sid: int) -> str | None:
    """Decode the roast event carried in the low 4 bits of sid."""
    return EVENT_FLAGS.get(sid & 15)


def sid_with_event(base_sid: int, event: str | None) -> int:
    """Set the low 4 bits of a sid to the flag for ``event``."""
    if event is None:
        return base_sid & ~15
    for bits, name in EVENT_FLAGS.items():
        if name == event:
            return (base_sid & ~15) | bits
    raise ValueError(f'unknown event {event!r}; expected one of {sorted(EVENT_FLAGS.values())}')
