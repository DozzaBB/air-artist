"""Sewing progress: stitch rate, time to the next colour change and to the finish."""

from __future__ import annotations

import time
from collections import deque

from .protocol import State, Status

NOMINAL_SPM = 400  # the Air Artist's rated top speed
RATE_WINDOW = 45.0  # seconds of actual sewing time the rate is averaged over
MIN_SAMPLE = 5.0  # sewing time needed before the measured rate replaces the nominal one
SEWING = (State.RUNNING, State.JUMP)


class RateMeter:
    """Stitches per minute, measured only while the machine is sewing.

    The window counts sewing time, not wall time, so pauses and colour changes neither
    drag the rate down nor make it forget what it measured.
    """

    def __init__(self) -> None:
        self._window: deque[tuple[float, int]] = deque()  # (seconds, stitches)
        self._last: tuple[float, int, bool] | None = None

    def update(self, status: Status, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        sewing = status.state in SEWING
        if self._last and sewing and self._last[2]:
            dt, ds = now - self._last[0], status.stitch - self._last[1]
            if 0 < dt < 5 and ds >= 0:
                self._window.append((dt, ds))
                while sum(d for d, _ in self._window) - self._window[0][0] > RATE_WINDOW:
                    self._window.popleft()
        self._last = (now, status.stitch, sewing)

    def rate(self) -> tuple[float, bool]:
        """(stitches per minute, is_estimate)."""
        secs = sum(d for d, _ in self._window)
        stitches = sum(s for _, s in self._window)
        if secs >= MIN_SAMPLE and stitches > 0:
            return stitches / secs * 60, False
        return NOMINAL_SPM, True


def colour_timing(block_starts: list[int], total: int, stitch: int, spm: float) -> dict:
    """Remaining stitches and seconds per colour block.

    block_starts are design entry indices (entry 0 is the origin, so the first block starts
    at 1) and stitch is the machine's stitch pointer: stitches up to it are done.
    """
    per_sec = spm / 60 if spm > 0 else 0
    ends = [b - 1 for b in block_starts[1:]] + [total]
    colours = []
    current = None
    for n, (start, end) in enumerate(zip(block_starts, ends), start=1):
        size = max(0, end - start + 1)
        left = max(0, min(size, end - max(stitch, start - 1)))
        if current is None and left > 0:
            current = n
        colours.append({"number": n, "stitches_left": left,
                        "seconds_left": round(left / per_sec) if per_sec else None})
    finish_left = max(0, total - stitch)
    out = {
        "colours": colours,
        "current": current,
        "finish_stitches_left": finish_left,
        "finish_seconds": round(finish_left / per_sec) if per_sec else None,
        "change_seconds": None,
        "change_stitches_left": None,
        "next": None,
    }
    if current is not None and current < len(colours):
        out["change_stitches_left"] = colours[current - 1]["stitches_left"]
        out["change_seconds"] = colours[current - 1]["seconds_left"]
        out["next"] = current + 1
    return out
