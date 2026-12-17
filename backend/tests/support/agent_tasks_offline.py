"""Exercise the benchmark CLI with the synthetic request observer, offline only."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch

from scripts.benchmark.agent_tasks import cli
from scripts.benchmark.agent_tasks.core import config
from support import agent_tasks_observer


def binding(*, markers: dict[str, str] | None = None) -> config.ObserverBinding:
    source = Path(agent_tasks_observer.__file__)
    descriptor = agent_tasks_observer.descriptor(markers=markers).model_copy(update={"digest": hashlib.sha256(source.read_bytes()).hexdigest()})
    return config.ObserverBinding(descriptor, "support.agent_tasks_observer:install", source.parents[1], ("LogicalBoundary", "PhysicalObserver"))


def main(argv: list[str] | None = None) -> int:
    parser = cli.build_parser()
    args = parser.parse_args(argv)
    if args.command not in ("plan", "run") or getattr(args, "live", False):
        parser.error("the observer fixture supports offline plan and run only")
    with patch.object(config, "APPROVED_OBSERVERS", (binding(),)):
        return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
