"""End-to-end MCP test: real stdio client -> MCP server -> daemon -> simulator.

Starts its own simulator daemon on a private socket, then drives the MCP tools
exactly as Claude would.

Run:  .venv/bin/python tests/test_mcp.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp import ClientSession                                    # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_artisan import FakeArtisan                             # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = '') -> None:
    (PASSED if condition else FAILED).append(name)
    print(f'  {"PASS" if condition else "FAIL"}  {name}  {"" if condition else detail}')


def payload(result: object) -> dict:
    """Pull the JSON body out of a tool result."""
    structured = getattr(result, 'structuredContent', None)
    if isinstance(structured, dict):
        return structured.get('result', structured)
    content = getattr(result, 'content', None) or []
    if content and getattr(content[0], 'text', None):
        return json.loads(content[0].text)
    return {}


async def main() -> int:
    print('end-to-end: MCP stdio client -> server -> daemon -> simulator')

    daemon = await asyncio.create_subprocess_exec(
        str(ROOT / '.venv/bin/python'), '-m', 'artisan_mcp.daemon',
        '--simulate', '--ws-port', '8801',
        cwd=str(ROOT), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    await asyncio.sleep(2.5)
    if daemon.returncode is not None:
        err = (await daemon.stderr.read()).decode()
        print('daemon died:', err[-2000:])
        return 1

    # Artisan must be in the loop for the machine's temperature unit to be known;
    # without it the guard correctly refuses to add heat.
    artisan = FakeArtisan(url='ws://127.0.0.1:8801/ws', unit='F')
    poller = asyncio.create_task(artisan.run(duration=90.0, interval=0.5))
    await asyncio.sleep(1.5)

    try:
        params = StdioServerParameters(
            command=str(ROOT / '.venv/bin/python'),
            args=['-m', 'artisan_mcp.mcp_server'],
            cwd=str(ROOT),
            env={**os.environ},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                check('server initializes', init.server_info.name == 'artisan-roaster',
                      str(init.server_info))

                tools = await session.list_tools()
                names = sorted(t.name for t in tools.tools)
                expected = {'roast_status', 'roast_arm', 'roast_disarm', 'set_heater', 'set_fan',
                            'set_drum', 'set_machine_pid', 'emergency_stop', 'mark_roast_event',
                            'simulator_charge'}
                check('all tools exposed', expected.issubset(set(names)), str(names))
                check('every tool documented',
                      all(t.description for t in tools.tools),
                      str([t.name for t in tools.tools if not t.description]))

                st = payload(await session.call_tool('roast_status', {}))
                check('status reachable through MCP', st.get('ok') is True, json.dumps(st)[:400])
                check('status reports simulator link', st.get('link', {}).get('kind') == 'simulator',
                      json.dumps(st.get('link', {})))
                check('unit learned from Artisan handshake',
                      st.get('machine', {}).get('unit') == 'F'
                      and st['machine'].get('unit_known') is True,
                      json.dumps(st.get('machine', {})))

                pr = payload(await session.call_tool('roaster_probe', {}))
                check('probe works through MCP', pr.get('ok') is True, json.dumps(pr)[:300])

                r = payload(await session.call_tool('set_heater', {'percent': 50}))
                check('heater refused while disarmed', r.get('ok') is False, json.dumps(r))

                r = payload(await session.call_tool('roast_arm', {'minutes': 3, 'note': 'mcp test'}))
                check('arm via MCP', r.get('ok') is True, json.dumps(r))

                r = payload(await session.call_tool('set_fan', {'percent': 60}))
                check('fan set via MCP', r.get('ok') is True, json.dumps(r))

                r = payload(await session.call_tool('set_heater', {'percent': 20}))
                check('heater set via MCP', r.get('ok') is True, json.dumps(r))

                r = payload(await session.call_tool('set_heater', {'percent': 99}))
                check('over-limit heater refused via MCP', r.get('ok') is False, json.dumps(r))

                r = payload(await session.call_tool('simulator_charge', {}))
                check('simulator charge', r.get('ok') is True, json.dumps(r))

                r = payload(await session.call_tool('mark_roast_event', {'event': 'dry_end'}))
                check('event name normalized and accepted', r.get('ok') is True, json.dumps(r))

                r = payload(await session.call_tool('mark_roast_event', {'event': 'NONSENSE'}))
                check('bad event name rejected', r.get('ok') is False, json.dumps(r))

                r = payload(await session.call_tool('set_machine_pid',
                                                    {'enabled': True, 'setpoint': 200}))
                check('machine PID + setpoint', r.get('ok') is True, json.dumps(r))

                r = payload(await session.call_tool('emergency_stop', {}))
                check('emergency stop via MCP', r.get('ok') is True, json.dumps(r))

                st = payload(await session.call_tool('roast_status', {}))
                check('heater zero after stop', st.get('machine', {}).get('heater_pct') == 0,
                      json.dumps(st.get('machine', {})))
                check('audit counted writes', st.get('writes_injected', 0) >= 4,
                      str(st.get('writes_injected')))
    finally:
        artisan.stop()
        try:
            await asyncio.wait_for(poller, timeout=8)
        except (asyncio.TimeoutError, Exception):  # pylint: disable=broad-except
            poller.cancel()
        daemon.terminate()
        try:
            await asyncio.wait_for(daemon.wait(), timeout=5)
        except asyncio.TimeoutError:
            daemon.kill()

    print(f'\n{len(PASSED)} passed, {len(FAILED)} failed')
    for f in FAILED:
        print('  -', f)
    return 1 if FAILED else 0


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
