"""Exercise the benchmark CLI with synthetic request and compaction observers, offline only."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch

from scripts.benchmark.agent_tasks import cli
from scripts.benchmark.agent_tasks.core import config
from support import agent_tasks_compaction, agent_tasks_observer

# Protocol markers the fixture observer counts in every request it sees. They
# are fixed here, never chosen per experiment, so one approved identity serves
# every offline run. Counts only: a task reads how often each literal occurs.
MARKERS: dict[str, str] = {
    "artifact_handles": "## Available artifact handles",
    "durable_authority_contract": "## Durable context authority contract",
    # The closing tag: the authority contract names the opening tag itself.
    "durable_context_data": "</durable_context_data>",
    "tool_result_contract": "Tool-result JSON envelopes separate reported execution metadata",
    "tool_result_envelope": '"deerflow_tool_meta":',
}


def binding(*, markers: dict[str, str] | None = MARKERS) -> config.ObserverBinding:
    source = Path(agent_tasks_observer.__file__)
    descriptor = agent_tasks_observer.descriptor(markers=markers).model_copy(update={"digest": hashlib.sha256(source.read_bytes()).hexdigest()})
    return config.ObserverBinding(descriptor, "support.agent_tasks_observer:install", source.parents[1], ("LogicalBoundary", "PhysicalObserver"))


def compaction_binding() -> config.ObserverBinding:
    return config.ObserverBinding(agent_tasks_compaction.descriptor(), "support.agent_tasks_compaction:install", Path(agent_tasks_compaction.__file__).parents[1])


def main(argv: list[str] | None = None) -> int:
    parser = cli.build_parser()
    args = parser.parse_args(argv)
    if args.command not in ("plan", "run", "pipeline") or getattr(args, "live", False):
        parser.error("the observer fixture supports offline plan, run and pipeline only")
    with patch.object(config, "APPROVED_OBSERVERS", (binding(), compaction_binding())):
        return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
