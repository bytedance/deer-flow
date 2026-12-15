"""Transient terminal frames and plain stage logs during blocking work."""

import sys
import threading
import time
from collections.abc import Callable
from itertools import cycle

from .console import fit, interactive, terminal_size
from .formatting import plain

# The observer reads the current phase. Only a terminal needs a rendered panel.
Panel = Callable[[float, int, str], list[str]]


class Progress:
    def __init__(self, *, enabled: bool, first: str = "Loading experiment and tasks"):
        self.stream = sys.stderr
        self._first = first
        self.enabled = enabled and callable(getattr(self.stream, "isatty", None))
        self.tty = self.enabled and interactive(self.stream)
        self.started = time.monotonic()
        self._frames = cycle("|/-\\")
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._stage = ""
        self._widths: list[int] = []
        self._timer: threading.Thread | None = None
        self._watch: Callable[[], str] | None = None
        self._panel: Panel | None = None

    def __enter__(self):
        self.show(self._first)
        if self.tty:
            self._start_timer()
        return self

    def __exit__(self, *exc):
        if self._timer:
            self._stopped.set()
            self._timer.join()
            self._clear()

    def _start_timer(self) -> None:
        if self._timer is None:
            self._timer = threading.Thread(target=self._tick, name="agent-tasks-progress", daemon=True)
            self._timer.start()

    def _tick(self) -> None:
        while not self._stopped.wait(0.15 if self.tty else 0.5):
            with self._lock:
                self._refresh()

    def _write(self, text: str) -> None:
        if self.enabled:
            try:
                print(text, file=self.stream, end="", flush=True)
            except (OSError, ValueError):
                self.enabled = False
                self._stopped.set()

    def log(self, message: str) -> None:
        """Leave a permanent message above the transient display."""
        if self.enabled:
            with self._lock:
                self._clear()
                self._stage = ""
                self._write(message + "\n")

    def show(self, stage: str) -> None:
        """Replace any observer synchronously before the runner touches evidence."""
        if self.enabled:
            with self._lock:
                self._watch = self._panel = None
                self._stage = plain(stage)
                if self.tty:
                    self._refresh()
                else:
                    self._write(self._stage + "\n")

    def watch(self, observe: Callable[[], str], panel: Panel) -> None:
        if self.enabled:
            with self._lock:
                self._watch, self._panel = observe, panel
                self._refresh()
                self._start_timer()

    def _refresh(self) -> None:
        if self._watch:
            stage = self._watch()
            if not self.tty and stage != self._stage:
                self._write(plain(stage) + "\n")
            self._stage = stage
        if self.tty and self._stage:
            now = time.monotonic()
            width, height = terminal_size(self.stream)
            lines = self._panel(now, width, self._stage) if self._panel else [f"{now - self.started:.1f}s  {self._stage}"]
            lines[0] = f"{next(self._frames)} {lines[0]}"
            self._draw(lines[:height], width)

    def _draw(self, lines: list[str], width: int) -> None:
        if len(lines) < len(self._widths):
            self._clear()
        rows = []
        previous = self._widths
        self._widths = []
        for index, text in enumerate(lines):
            line, used = fit(plain(text), width)
            padding = min(width, previous[index]) - used if index < len(previous) else 0
            rows.append(line + " " * padding)
            self._widths.append(used)
        self._write(self._home(len(previous)) + "\n\r".join(rows))

    @staticmethod
    def _home(rows: int) -> str:
        return f"\r\033[{rows - 1}A" if rows > 1 else "\r"

    def _clear(self) -> None:
        if self._widths:
            home = self._home(len(self._widths))
            # Erase in place even if a resize made the previous frame wider.
            width, _ = terminal_size(self.stream)
            self._write(home + "\n\r".join(" " * min(width, used) for used in self._widths) + home)
            self._widths.clear()
