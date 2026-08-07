"""Append-only capture of every frame crossing the wire.

Phase 1 of specs/heat-cutoff-override.html. Every roast on this machine dies in
a 160–169 °C band with ``AH`` going to 0, and nobody has yet seen what crosses
the wire at that moment. The bridge relays frames but has never recorded them,
so the question "did Artisan send {[AH 0]}, or did the machine volunteer AH:0?"
is unanswerable from anything on disk.

One line of JSON per frame:

    {"t": 1786…, "mono": 12.34, "dir": "out", "source": "artisan", "frame": "{[RD A0]}"}
    {"t": 1786…, "mono": 12.36, "dir": "in",  "source": "machine", "frame": "{0,BT:…}"}

``source`` is the point of the exercise: ``artisan`` for a request relayed from
the app, ``bridge`` for one this daemon injected, ``machine`` for a response. A
write from Artisan and a write from the bridge must never be confusable when
reading the capture back.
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
from pathlib import Path
from typing import Final

_log: Final[logging.Logger] = logging.getLogger(__name__)

DEFAULT_PATH: Final[Path] = Path(os.path.expanduser('~/.artisan-mcp/frames.jsonl'))

# A 20-minute roast at ~1 Hz is a few thousand lines, so a single roast is never
# the problem. Many roasts across many days is, hence the cap and one rollover.
DEFAULT_MAX_BYTES: Final[int] = 32 * 1024 * 1024


class FrameLog:
    """Append frames to a JSON-lines file, with a single-generation rollover."""

    __slots__ = ['path', 'max_bytes', 'enabled', '_started', '_written', '_failed']

    def __init__(self, path: Path | None = None, max_bytes: int = DEFAULT_MAX_BYTES,
                 enabled: bool = True) -> None:
        self.path = path or DEFAULT_PATH
        self.max_bytes = max_bytes
        self.enabled = enabled
        self._started = time.monotonic()
        self._written = 0
        self._failed = 0

    def append(self, direction: str, source: str, frame: str | None) -> None:
        """Record one frame. Never raises -- capture must not break a roast."""
        if not self.enabled or frame is None:
            return
        record = {
            't': round(time.time(), 3),
            'mono': round(time.monotonic() - self._started, 3),
            'dir': direction,
            'source': source,
            'frame': frame.strip(),
        }
        try:
            self._rotate_if_needed()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(record) + '\n')
            self._written += 1
        except OSError as e:
            # Log the first failure only: a full disk should not produce one
            # error line per sample for the rest of the roast.
            self._failed += 1
            if self._failed == 1:
                _log.error('frame log write failed (%s); further errors suppressed', e)

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.exists() and self.path.stat().st_size >= self.max_bytes:
                previous = self.path.with_suffix('.jsonl.1')
                if previous.exists():
                    previous.unlink()
                self.path.rename(previous)
                _log.info('frame log rotated to %s', previous)
        except OSError as e:
            _log.error('frame log rotation failed: %s', e)

    def stats(self) -> dict[str, object]:
        return {
            'path': str(self.path),
            'enabled': self.enabled,
            'frames_written': self._written,
            'write_failures': self._failed,
            'size_bytes': self.path.stat().st_size if self.path.exists() else 0,
        }
