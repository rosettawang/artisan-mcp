"""Slide Artisan's followed curve later in time, on the wire.

Owner, Nov 29, 2026: "after popping, you should also slide the background so that
it goes back to your current temperature once you start the heating again" --
"bean temp not env temp".

Artisan's PID, when following a background, sends the machine a target (``TS``)
about every 1.5 s, and that target tracks the background's BEAN temperature
(checked on roast #31: within a few degrees of the background BT, ~28 F below its
ET). Official Artisan has no outside command to move its background. But the
bridge sees every TS Artisan sends, so it can do the equivalent itself: remember
the targets, and when the heat comes back after a pop cut, forward the target
Artisan sent ``delay`` seconds ago instead of the current one. Choosing ``delay``
so that target equals the beans' temperature now is exactly sliding the
background later until the curve meets the beans.

* History holds Artisan's ORIGINAL targets, so a second slide is computed against
  the unslid plan and simply replaces the first -- slides add up correctly.
* Sliding later can only lower the target relative to Artisan's plan, because the
  plan rises. It never adds heat beyond what Artisan asked for.
* Artisan's own screen does not show the slide: its background and SV display do
  not move. The bridge's status and audit log do.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field


@dataclass
class PlanSlide:
    max_history_s: float = 3 * 3600.0
    delay: float = 0.0
    hold: float | None = None          # used while the slid time is before any history
    _t: list[float] = field(default_factory=list)
    _v: list[float] = field(default_factory=list)

    def record(self, t: float, target: float) -> None:
        """Remember one target exactly as Artisan sent it."""
        if self._t and t < self._t[-1]:
            return
        self._t.append(t)
        self._v.append(target)
        while self._t and self._t[-1] - self._t[0] > self.max_history_s:
            self._t.pop(0)
            self._v.pop(0)

    def target(self, t: float, artisan_target: float) -> float:
        """What to forward to the machine instead of ``artisan_target`` at time t."""
        if self.delay <= 0:
            return artisan_target
        when = t - self.delay
        if not self._t or when < self._t[0]:
            return self.hold if self.hold is not None else artisan_target
        i = bisect.bisect_right(self._t, when) - 1
        return self._v[i]

    def slide_to(self, t: float, bean_temp: float) -> dict:
        """Choose the delay so the forwarded target equals ``bean_temp`` now.

        Picks the most recent moment Artisan's own target was at or below the
        beans' temperature. If the plan never was that low (the beans cooled below
        everything on record), hold the target at the beans' temperature until the
        replayed plan catches up."""
        if not self._t:
            return {'ok': False, 'error': 'no targets from Artisan seen yet -- is its PID following a background?'}
        before = self.delay
        idx = None
        for i in range(len(self._v) - 1, -1, -1):
            if self._v[i] <= bean_temp:
                idx = i
                break
        if idx is None:
            self.delay = t - self._t[0] + 1e-6
            self.hold = bean_temp
        else:
            self.delay = t - self._t[idx]
            self.hold = None
        return {'ok': True, 'delay_s': round(self.delay, 1), 'previous_delay_s': round(before, 1),
                'target_now': round(self.target(t, self._v[-1]), 1),
                'artisan_target_now': self._v[-1], 'bean_temp': bean_temp}

    def reset(self) -> None:
        self.delay = 0.0
        self.hold = None
        self._t.clear()
        self._v.clear()
