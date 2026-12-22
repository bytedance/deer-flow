"""Growth-rate check for scans that must stay linear on adversarial input.

A fixed time limit passes on a fast machine and fails on a loaded runner, so
``growth`` compares the same call on a small and a large input instead. Time is
the CPU time of the calling thread, which does not count while other processes
hold the core (except on Windows, see below), and each size is the best of
several samples that repeat the call for a few milliseconds. Over a 16x larger
input a linear scan grows about 16x (less when fixed costs dominate the small
input) and a quadratic one about 256x.

On Windows the thread CPU clock advances in steps of about 15.6 ms, longer than a
sample, so it reads a short sample as zero. ``perf_counter`` is used there.
Unlike the CPU clock it also counts time while other processes hold the core,
which taking the best sample only limits.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from timeit import Timer

SCALE = 16
# Four times the linear growth and a quarter of the quadratic one.
LINEAR_LIMIT = 64
_CLOCK = time.perf_counter if os.name == "nt" else time.thread_time


def _best_time(call: Callable[[], object], *, samples: int, sample_seconds: float = 0.005) -> float:
    # timeit suspends cyclic GC only during each timed loop and restores its
    # previous state even on error. A full collection scans the entire pytest
    # worker and can cost more than the scan we measure.
    timer = Timer(call, timer=_CLOCK)
    repeats = 1
    while timer.timeit(number=repeats) < sample_seconds and repeats < 1 << 12:
        repeats *= 4
    return min(timer.repeat(repeat=samples, number=repeats)) / repeats


def growth(run: Callable[[int], object], size: int) -> float:
    """Return how much more time ``run(size * SCALE)`` takes than ``run(size)``."""
    small = _best_time(lambda: run(size), samples=5)
    large = _best_time(lambda: run(size * SCALE), samples=3)
    return large / small
