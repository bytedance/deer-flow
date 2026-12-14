"""Terminal output for the plan command. The planner itself stays silent by default."""

from __future__ import annotations

import json
import os
import shlex
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import cycle
from pathlib import Path

from .bundle import EXPERIMENT_FILE, ExperimentRecord
from .config import is_scripted, leaf_paths, merged_models
from .spec import ExperimentSpec, TaskSpec


@contextmanager
def plan_progress(*, enabled: bool) -> Iterator[Callable[[str], None] | None]:
    """Show each stage immediately, including while a Gateway process is starting."""
    if not enabled:
        yield None
        return

    stream = sys.stderr
    initial = "Loading experiment and tasks"
    if not stream.isatty() or os.environ.get("TERM") == "dumb":

        def log(message: str) -> None:
            print(message, file=stream, flush=True)

        log(initial)
        yield log
        return

    # The main thread blocks in subprocess.run for each arm. Only the timer
    # runs in the background. Never leave a live writer behind on Ctrl-C.
    started = time.monotonic()
    stopped = threading.Event()
    lock = threading.Lock()
    frames = cycle("|/-\\")
    stage = initial
    previous_width = 0

    def draw(message: str | None = None) -> None:
        nonlocal stage, previous_width
        with lock:
            if message is not None:
                stage = message
            try:
                columns = os.get_terminal_size(stream.fileno()).columns
            except (AttributeError, OSError):
                columns = 0
            width = max(1, (columns or 80) - 1)
            line = f"{next(frames)} {time.monotonic() - started:.1f}s  {stage}"[:width]
            print("\r" + line.ljust(min(width, previous_width)), file=stream, end="", flush=True)
            previous_width = len(line)

    def tick() -> None:
        while not stopped.wait(0.12):
            draw()

    draw()
    timer = threading.Thread(target=tick, daemon=True)
    timer.start()
    try:
        yield draw
    finally:
        stopped.set()
        timer.join()
        print("\r" + " " * previous_width + "\r", file=stream, end="", flush=True)


def _change(spec: ExperimentSpec) -> str:
    """Show simple arm overrides, never expand a model, headers or other config trees."""
    from .plan import changed_paths, format_path

    paths = changed_paths(spec)
    if len(paths) != 1:
        return f"{spec.declared_lever} ({len(paths)} changes, see --json)"
    section, keys = paths[0]
    name = format_path(keys, "context" if section == "context" else "")
    values = []
    for arm in ("control", "treatment"):
        patch = leaf_paths(getattr(spec.arms[arm], section))
        if keys not in patch:
            values.append("inherited")
        elif isinstance(patch[keys], bool | float | int) or patch[keys] is None:
            values.append(json.dumps(patch[keys]))
        else:
            return f"{name} (see --json for values)"
    return f"{name}   control={values[0]}  treatment={values[1]}"


def _preview(items: list[str]) -> str:
    names = ", ".join(items[:3])
    return names if len(items) <= 3 else f"{names} (+{len(items) - 3} more, see --json)"


def _plain(text: str) -> str:
    """Keep paths and config-derived labels on a single terminal line."""
    return "".join(char if char.isprintable() else "?" for char in text)


def plan_summary(record: ExperimentRecord, spec: ExperimentSpec, tasks: list[TaskSpec], experiment: str, out: Path | None) -> str:
    """Summarize what changed and what a *future* run would execute."""
    count = len(record.tasks)
    repeats = record.trials
    size = f"{count} task{'s' if count != 1 else ''} x 2 arms x {repeats} repetition{'s' if repeats != 1 else ''}"
    models = [model for _, _, _, model in merged_models(spec, tasks)]
    live = any(not is_scripted(model) for model in models)
    mode = "Scripted model. This checks the pipeline only."
    if live:
        names = list(dict.fromkeys(str(model.get("name") or "unnamed") for model in models))
        mode = f"{_preview(names)} (requires --live, provider charges may apply)"
    title = "Plan ready"
    if sys.stdout.isatty() and os.environ.get("TERM") != "dumb" and "NO_COLOR" not in os.environ and os.name != "nt":
        title = f"\033[1;32m{title}\033[0m"
    diff = _preview(record.descriptor_diff)
    if record.descriptor_diff == ["effective_policies.deferred_tools"]:
        diff += " (tool list unchanged)"
    lines = [
        "",
        f"  Setting      {_change(spec)}",
        f"  Agent diff   {diff}",
        f"  Tasks        {_preview(list(record.tasks))}",
        f"  Planned run  {count * 2 * repeats} trials ({size})",
        f"  Run mode     {mode}",
    ]
    if out is not None:
        lines.append(f"  Saved        {out / EXPERIMENT_FILE}")
    command = f"run {shlex.quote(experiment)}{' --live' if live else ''} --out NEW_DIR"
    lines.extend(["", f"Next  uv run python -m scripts.benchmark.agent_tasks {command}"])
    return f"{title}  {record.name}  |  0 model calls\n" + "\n".join(map(_plain, lines))
