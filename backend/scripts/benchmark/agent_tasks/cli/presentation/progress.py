"""Immediate stage messages and a temporary spinner during blocking work."""

import sys
import threading
import time
from itertools import cycle

from .console import interactive, terminal_size
from .formatting import plain


class Progress:
    def __init__(self, *, enabled: bool):
        self.enabled = enabled
        self.stream = sys.stderr
        self.tty = enabled and interactive(self.stream)
        self.started = time.monotonic()
        self._frames = cycle("|/-\\")
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._stage = ""
        self._previous = 0
        self._timer = None

    def __enter__(self):
        self.show("Loading experiment and tasks")
        if self.tty:
            self._timer = threading.Thread(target=self._tick, daemon=True)
            self._timer.start()
        return self

    def __exit__(self, *exc):
        if self._timer:
            self._stopped.set()
            self._timer.join()
            print("\r" + " " * self._previous + "\r", file=self.stream, end="", flush=True)

    def _tick(self) -> None:
        while not self._stopped.wait(0.12):
            with self._lock:
                self._draw()

    def show(self, stage: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._stage = plain(stage)
            if self.tty:
                self._draw()
            else:
                print(self._stage, file=self.stream, flush=True)

    def _draw(self) -> None:
        width, _ = terminal_size(self.stream)
        line = f"{next(self._frames)} {time.monotonic() - self.started:.1f}s  {self._stage}"[:width]
        print("\r" + line.ljust(min(width, self._previous)), file=self.stream, end="", flush=True)
        self._previous = len(line)
