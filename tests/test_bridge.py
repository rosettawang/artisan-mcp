"""Integration test: fake Artisan + bridge + simulator + control socket.

Run:  .venv/bin/python tests/test_bridge.py
Exits non-zero on the first failure.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artisan_mcp import protocol                      # noqa: E402
from artisan_mcp.bridge import Bridge, to_celsius     # noqa: E402
from artisan_mcp.daemon import ControlServer          # noqa: E402
from artisan_mcp.roaster import SimulatorLink         # noqa: E402
from artisan_mcp.safety import Guard, Limits          # noqa: E402
from fake_artisan import FakeArtisan                  # noqa: E402

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = '') -> None:
    if condition:
        PASSED.append(name)
        print(f'  PASS  {name}')
    else:
        FAILED.append(name)
        print(f'  FAIL  {name}  {detail}')


# ---------------------------------------------------------------------------


def test_protocol() -> None:
    print('\nprotocol codec')
    # Exact frames Artisan's create_msg() produces, per artisanlib/kaleido.py.
    check('request no value', protocol.encode_request('PI') == '{[PI]}\n',
          repr(protocol.encode_request('PI')))
    check('request str var', protocol.encode_request('TU', 'F') == '{[TU F]}\n',
          repr(protocol.encode_request('TU', 'F')))
    check('request int var drops decimals', protocol.encode_request('HP', 55.4) == '{[HP 55]}\n',
          repr(protocol.encode_request('HP', 55.4)))
    check('request float var keeps one decimal', protocol.encode_request('TS', 210.55) == '{[TS 210.6]}\n',
          repr(protocol.encode_request('TS', 210.55)))
    check('request float var strips trailing zero', protocol.encode_request('TS', 210.0) == '{[TS 210]}\n',
          repr(protocol.encode_request('TS', 210.0)))
    check('non-numeric value passes through', protocol.encode_request('SC', 'AR') == '{[SC AR]}\n',
          repr(protocol.encode_request('SC', 'AR')))

    check('decode request with value', protocol.decode_request('{[HP 50]}\n') == ('HP', '50'))
    check('decode request bare', protocol.decode_request('{[PI]}\n') == ('PI', None))
    check('decode garbage is None', protocol.decode_request('hello') is None)

    r = protocol.decode_response('{1,BT:210.5,ET:230.0,HP:50,TU:F}')
    check('decode response types',
          r == {'sid': 1, 'BT': 210.5, 'ET': 230.0, 'HP': 50, 'TU': 'F'}, repr(r))
    check('decode response rejects short', protocol.decode_response('{}') is None)
    check('decode response rejects unbracketed', protocol.decode_response('1,BT:2') is None)

    check('event flag from sid', protocol.event_flag(0x11) == 'CHARGE', hex(0x11))
    check('event flag none', protocol.event_flag(0x10) is None)
    check('sid_with_event sets low bits', protocol.sid_with_event(0x10, 'DROP') == 0x18)
    check('sid_with_event clears', protocol.sid_with_event(0x18, None) == 0x10)
    try:
        protocol.sid_with_event(1, 'NOPE')
        check('sid_with_event rejects unknown', False)
    except ValueError:
        check('sid_with_event rejects unknown', True)

    check('celsius passthrough', to_celsius(200.0, 'C') == 200.0)
    check('fahrenheit conversion', abs(to_celsius(392.0, 'F') - 200.0) < 1e-9)


def test_safety() -> None:
    print('\nsafety interlocks')
    g = Guard(limits=Limits())
    hot = {'BT': 180.0, 'ET': 200.0, 'HP': 40.0, 'FC': 50.0, '_unit_known': True}

    check('write refused while disarmed', not g.check('HP', 50, hot).allowed)
    g.arm(10, 'test')
    check('armed', g.armed)

    check('heater within limits allowed', g.check('HP', 55, hot).allowed)
    check('heater above max refused', not g.check('HP', 95, hot).allowed)
    check('heater step too big refused', not g.check('HP', 80, hot).allowed)
    check('airflow interlock blocks heat with low fan',
          not g.check('HP', 50, {'BT': 100.0, 'ET': 120.0, 'HP': 40.0, 'FC': 5.0,
                                 '_unit_known': True}).allowed)
    check('fan drop blocked while hot', not g.check('FC', 5, hot).allowed)
    check('fan raise always fine', g.check('FC', 70, hot).allowed)
    check('drum floor enforced', not g.check('RC', 2, hot).allowed)
    check('BT ceiling blocks added heat',
          not g.check('HP', 45, {'BT': 260.0, 'ET': 270.0, 'HP': 40.0, 'FC': 60.0,
                                 '_unit_known': True}).allowed)
    check('reducing heat allowed at BT ceiling',
          g.check('HP', 20, {'BT': 260.0, 'ET': 270.0, 'HP': 40.0, 'FC': 60.0,
                             '_unit_known': True}).allowed)

    # The machine will not report its unit, so a Celsius ceiling cannot be checked
    # against an unlabelled number. Adding heat must fail closed; removing it must not.
    unknown = {'BT': 180.0, 'ET': 200.0, 'HP': 40.0, 'FC': 50.0, '_unit_known': False}
    check('TS refused while unit unknown', not g.check('TS', 150, unknown).allowed)
    known_f = dict(hot, _unit_known=True)
    check('TS in Celsius inside range allowed', g.check('TS', 169.4, known_f).allowed)   # 337 F
    check('TS above BT ceiling refused', not g.check('TS', 260, known_f).allowed)
    d = g.check('HP', 50, unknown)
    check('heat increase refused when unit unknown', not d.allowed, d.reason)
    check('refusal explains the unit gap', 'unit' in d.reason.lower(), d.reason)
    check('heat decrease allowed when unit unknown', g.check('HP', 20, unknown).allowed)
    check('fan unaffected by unknown unit', g.check('FC', 70, unknown).allowed)
    check('non-writable var refused', not g.check('BT', 100, hot).allowed)
    check('out of protocol range refused', not g.check('HP', 500, hot).allowed)

    capped = Guard(limits=Limits(max_arm_minutes=5))
    d = capped.arm(999)
    check('arm window capped', d.allowed and capped.arm_seconds_left <= 5 * 60 + 1)
    check('negative arm refused', not capped.arm(-1).allowed)

    g.disarm()
    check('disarm blocks writes', not g.check('HP', 41, hot).allowed)


async def test_integration() -> None:
    print('\nintegration: fake Artisan -> bridge -> simulator')
    sock = Path('/tmp/artisan-mcp-test.sock')
    guard = Guard(limits=Limits(heater_max_step=100), audit_path=None)
    bridge = Bridge(SimulatorLink(), guard, host='127.0.0.1', port=8799, path='ws')
    control = ControlServer(bridge, socket_path=sock)
    await bridge.start()
    await control.start()

    async def call(op: str, **kw: object) -> dict:
        reader, writer = await asyncio.open_unix_connection(str(sock))
        writer.write((json.dumps({'op': op, **kw}) + '\n').encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), 8)
        writer.close()
        return json.loads(line)

    try:
        artisan = FakeArtisan(url='ws://127.0.0.1:8799/ws', unit='C')
        poller = asyncio.create_task(artisan.run(duration=14.0, interval=0.4))
        await asyncio.sleep(2.0)

        st = await call('status')
        check('artisan shows connected', st['artisan']['connected'] is True, json.dumps(st['artisan']))
        check('frames are being relayed', st['artisan']['frames_relayed'] > 2, str(st['artisan']))
        check('link reports simulator', st['link']['kind'] == 'simulator')
        check('unit tracked from handshake', st['machine']['unit'] == 'C', str(st['machine']['unit']))
        check('serial number read', st['machine']['serial_number'] == 'SIMULATOR', str(st['machine']))

        r = await call('probe')
        check('probe reads machine without arming', r['ok'] is True, json.dumps(r)[:300])
        check('probe returns temperatures', isinstance(r['machine']['BT'], (int, float)),
              json.dumps(r['machine']))
        check('probe sends only PI and RD', sorted(r['raw_frames']) == ['PI', 'RD'],
              str(sorted(r['raw_frames'])))

        r = await call('write', var='HP', value=60)
        check('write refused before arm', r['ok'] is False and 'disarm' in r['error'], json.dumps(r))

        r = await call('arm', minutes=5, note='integration test')
        check('arm succeeds', r['ok'] is True, json.dumps(r))

        r = await call('write', var='HP', value=60)
        check('heater write refused without airflow', r['ok'] is False, json.dumps(r))

        r = await call('write', var='FC', value=55)
        check('fan write accepted', r['ok'] is True and r['confirmed'] == 55, json.dumps(r))

        r = await call('write', var='HP', value=60)
        check('heater write accepted after fan', r['ok'] is True and r['confirmed'] == 60, json.dumps(r))

        r = await call('write', var='RC', value=40)
        check('drum write accepted', r['ok'] is True, json.dumps(r))

        # Artisan must observe the injected values on its own next poll.
        await asyncio.sleep(1.5)
        check('artisan sees injected heater', artisan.state.get('HP') == 60, str(artisan.state.get('HP')))
        check('artisan sees injected fan', artisan.state.get('FC') == 55, str(artisan.state.get('FC')))

        # Heat should actually move the simulated bean temperature.
        bt_before = float(artisan.state.get('BT', 0))
        await asyncio.sleep(5.0)
        bt_after = float(artisan.state.get('BT', 0))
        check('simulated BT rises under heat', bt_after > bt_before + 1.0, f'{bt_before:.1f} -> {bt_after:.1f}')

        st = await call('status')
        check('rate of rise computed', isinstance(st['machine']['ror_per_min'], (int, float)),
              str(st['machine']['ror_per_min']))
        check('ror is positive while heating', (st['machine']['ror_per_min'] or 0) > 0,
              str(st['machine']['ror_per_min']))

        # Idle polling must not look like a roast event. A sid whose low nibble is
        # 1 reads as a permanent CHARGE, which is the trap this guards.
        check('idle polls carry no event flag', artisan.events == [], str(artisan.events[:8]))

        # Event marking must reach Artisan through the sid low bits, exactly once.
        r = await call('mark_event', event='CHARGE')
        check('mark_event queued', r['ok'] is True, json.dumps(r))
        await asyncio.sleep(1.5)
        check('artisan received CHARGE flag', 'CHARGE' in artisan.events, str(artisan.events))
        check('CHARGE delivered exactly once', artisan.events.count('CHARGE') == 1,
              f'saw {artisan.events.count("CHARGE")}: {artisan.events[:8]}')

        r = await call('emergency_stop')
        check('emergency stop ok', r['ok'] is True, json.dumps(r))
        await asyncio.sleep(1.2)
        check('heater cut to zero', artisan.state.get('HP') == 0, str(artisan.state.get('HP')))
        check('fan opened fully', artisan.state.get('FC') == 100, str(artisan.state.get('FC')))

        r = await call('emergency_stop')
        check('emergency stop works while disarmed', r['ok'] is True, json.dumps(r))

        r = await call('disarm')
        check('disarm ok', r['ok'] is True)
        r = await call('write', var='HP', value=10)
        check('write refused after disarm', r['ok'] is False)

        r = await call('bogus_op')
        check('unknown op rejected', r['ok'] is False and 'unknown op' in r['error'])
        r = await call('write', var='BT', value=1)
        check('unwritable var rejected at daemon', r['ok'] is False)

        artisan.stop()
        await asyncio.wait_for(poller, timeout=6)
        check('artisan polled repeatedly', artisan.polls > 10, str(artisan.polls))
    finally:
        await control.stop()
        await bridge.stop()



# ---- cooling tray auto-off (owner, Dec 19, 2026) ------------------------

def test_cooling_clock_starts_on_drop_and_clears_on_cs0():
    import time as _t
    from artisan_mcp.bridge import Bridge
    b = Bridge.__new__(Bridge)
    b._cool_started = None
    b.cool_auto_off_s = 300.0
    b._cooling_note('EV', '8')
    check('cooling 1', bool(b._cool_started is not None))
    check('cooling 2', bool(not b.cooling_due(b._cool_started + 299)))
    check('cooling 3', bool(b.cooling_due(b._cool_started + 300)))
    b._cooling_note('CS', '0')
    check('cooling 4', bool(b._cool_started is None and not b.cooling_due()))
    b._cooling_note('CS', '1')
    check('cooling 5', bool(b._cool_started is not None))
    b._cooling_note('EV', '9')
    check('cooling 6', bool(b._cool_started is None))


def test_cooling_off_leaves_fan_alone_mid_roast():
    import asyncio as _a
    from artisan_mcp.bridge import Bridge

    class Link:
        def __init__(self): self.sent = []
        async def request(self, frame, timeout=1.0, source=''):
            self.sent.append(frame); return None

    class Guard:
        def audit(self, *a, **k): pass

    b = Bridge.__new__(Bridge)
    b.link, b.guard, b.state = Link(), Guard(), {'AH': 1, 'HP': 60}
    b._cool_started, b.last_cool_off = 1.0, None
    _a.run(b.cooling_off('test'))
    check('cooling 7', bool(any('CS' in f for f in b.link.sent) and not any('FC' in f for f in b.link.sent)))
    b.state = {'AH': 0, 'HP': 0}
    b.link.sent.clear()
    _a.run(b.cooling_off('test'))
    check('cooling 8', bool(any('FC' in f for f in b.link.sent)))



def main() -> int:
    test_protocol()
    test_safety()
    asyncio.run(test_integration())
    test_cooling_clock_starts_on_drop_and_clears_on_cs0()
    test_cooling_off_leaves_fan_alone_mid_roast()
    print(f'\n{len(PASSED)} passed, {len(FAILED)} failed')
    if FAILED:
        print('failures:')
        for f in FAILED:
            print('  -', f)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
