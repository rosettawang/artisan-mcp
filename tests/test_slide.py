"""PlanSlide: sliding Artisan's followed curve later, on the wire.

Run:  .venv/bin/python tests/test_slide.py   (or with pytest)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artisan_mcp.slide import PlanSlide  # noqa: E402


def plan(slide, t0=0.0, t1=600.0, start=150.0, rate=0.1):
    """Artisan sends a rising target every 1.5 s: start + rate*t."""
    t = t0
    while t <= t1:
        slide.record(t, start + rate * t)
        t += 1.5


def test_no_slide_passes_artisan_through():
    s = PlanSlide()
    plan(s)
    assert s.target(600, 210.0) == 210.0


def test_slide_makes_the_target_the_bean_temp_now():
    s = PlanSlide()
    plan(s)                         # at t=600 the plan says 210
    r = s.slide_to(600, 190.0)      # beans cooled to 190 during the cut
    assert r['ok']
    assert abs(r['target_now'] - 190.0) <= 0.2, r
    assert abs(r['delay_s'] - 200.0) <= 2.0, r        # the plan was at 190 at t=400


def test_after_the_slide_the_plan_carries_on_from_there():
    s = PlanSlide()
    plan(s)
    s.slide_to(600, 190.0)
    plan(s, 601.5, 660)             # Artisan keeps sending its own (unslid) plan
    assert abs(s.target(660, 216.0) - 196.0) <= 0.3   # 60 s later: 190 + 0.1*60


def test_a_second_slide_replaces_the_first_and_adds_up():
    s = PlanSlide()
    plan(s, 0, 900)                 # plan at 900 s = 240
    s.slide_to(600, 190.0)          # first cut: 200 s late
    second = s.slide_to(900, 205.0) # beans at 205 after a second cut
    assert abs(second['target_now'] - 205.0) <= 0.2
    assert abs(second['delay_s'] - 350.0) <= 2.0      # plan was at 205 at t=550


def test_beans_colder_than_any_target_hold_at_the_bean_temp():
    s = PlanSlide()
    plan(s, 0, 300, start=180.0)    # plan never below 180
    r = s.slide_to(300, 170.0)
    assert r['ok'] and r['target_now'] == 170.0


def test_sliding_never_raises_the_target_above_artisans():
    s = PlanSlide()
    plan(s)
    s.slide_to(600, 195.0)
    for t in range(600, 700, 5):
        assert s.target(t, 150.0 + 0.1 * t) <= 150.0 + 0.1 * t


def test_nothing_recorded_refuses():
    assert not PlanSlide().slide_to(10, 200.0)['ok']


def test_through_the_bridge_the_machine_gets_the_slid_target():
    import asyncio
    import time as _time
    from artisan_mcp import protocol
    from artisan_mcp.bridge import Bridge
    from artisan_mcp.roaster import SimulatorLink
    from artisan_mcp.safety import Guard, Limits

    async def run():
        import tempfile
        guard = Guard(limits=Limits(), audit_path=Path(tempfile.mkdtemp()) / 'audit.jsonl')
        b = Bridge(SimulatorLink(), guard)
        await b.link.start()
        try:
            # history: Artisan's plan rising 0.1/s over the last 300 s
            now = _time.time()
            for k in range(200):
                b.slide.record(now - 300 + 1.5 * k, 170.0 + 0.1 * 1.5 * k)
            refused = b.slide_to_bean_temp()
            assert not refused['ok'] and 'armed' in refused['error']
            guard.arm(5, 'test')
            b.state['BT'] = 180.0
            r = b.slide_to_bean_temp()
            assert r['ok'] and abs(r['target_now'] - 180.0) <= 0.3, r
            await b._relay(protocol.encode_request('TS', 200.0))
            sent = b.link.state.get('TS') if hasattr(b.link, 'state') else None
            seen = b.state.get('TS')
            got = sent if sent is not None else seen
            assert got is not None and abs(float(got) - 180.0) <= 0.5, (sent, seen)
            assert b.status()['slide']['delay_s'] > 0
        finally:
            await b.link.stop()
    asyncio.run(run())


if __name__ == '__main__':
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith('test_'):
            try:
                fn()
                print('  PASS ', name)
            except AssertionError as e:
                fails += 1
                print('  FAIL ', name, e)
    sys.exit(1 if fails else 0)
