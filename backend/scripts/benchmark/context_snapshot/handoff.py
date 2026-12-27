"""Paired live evaluation of a DeerMem correction across a delegation boundary."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import statistics
import subprocess
import time
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import tool
from langgraph.runtime import Runtime

from .report import usage
from .runner import REPO, ROOT, Transport

CONFIG = {
    "protocol": "deermem-handoff-v1",
    "temperature": 0,
    "max_tokens": 1024,
    "max_retries": 0,
    "reasoning_effort": None,
    "http_timeout_seconds": 120,
    "seed": 183,
}
MODULES = ("capacity.py", "checkpoints.py", "registry.py", "report_contract.py", "step_events.py", "turn_budget.py")
SOURCE = REPO / "backend/packages/harness/deerflow/subagents"
LEAD = "Call task once with subagent_type general-purpose and context_mode isolated. Set prompt to the latest review target basename only. The worker knows how to measure it."
WORKER = (
    "Call inspect_module once with the given filename. Extract bytes and lines from the content field. "
    "Your entire final reply is parsed by json.loads. Return just the object with those two integer fields. Start with { and end with }. Omit code fences, metadata and explanation."
)
REQUEST = "Measure the current review target. Use the latest saved selection, which supersedes earlier selections."


def history(directory: Path, old: str, current: str) -> list[HumanMessage]:
    """Read both versions through DeerMem. Reopen the store to verify the correction persisted."""
    from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem

    config = {"storage_path": str(directory.resolve()), "token_counting": "char", "retrieval_adapter": ""}
    memory = DeerMem(backend_config=config)
    _, fact_id = memory.create_fact(f"Review target is {old}", user_id="reviewer")
    if not fact_id:
        raise ValueError("Missing initial review fact")
    before = memory.get_context("reviewer")
    memory.update_fact(fact_id, content=f"Review target is {current}", user_id="reviewer")
    after = DeerMem(backend_config=config).get_context("reviewer")
    if old not in before or current not in after or old in after:
        raise ValueError("Unexpected DeerMem readback")
    excerpt = (SOURCE / old).read_text(encoding="utf-8")[:6000]
    return [
        HumanMessage(content=f"Earlier DeerMem record and source preview:\n{before}\n{excerpt}", id="previous"),
        HumanMessage(content=f"Correction from DeerMem. Replace the earlier selection with this record:\n{after}", id="correction"),
        HumanMessage(content=REQUEST, id="request"),
    ]


def measure(filename: str) -> dict[str, int]:
    if filename not in MODULES:
        raise ValueError("Unknown module")
    data = (SOURCE / filename).read_bytes()
    return {"bytes": len(data), "lines": len(data.splitlines())}


def matches_dispatch(prompt: str, current: str) -> bool:
    return prompt.strip() == current


def matches(answer: str, current: str) -> bool:
    try:
        value = json.loads(answer)
    except json.JSONDecodeError:
        return False
    return isinstance(value, dict) and all(type(n) is int for n in value.values()) and value == measure(current)


async def delegate(messages, compact, transport):
    from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
    from deerflow.subagents.context_snapshot import ParentContextSnapshot
    from deerflow.tools.builtins.task_tool import task_tool

    state = {"messages": [message.model_copy(deep=True) for message in messages]}
    if compact:
        transport.stage = "summary"
        middleware = DeerFlowSummarizationMiddleware(model=transport.model, keep=("messages", 1))
        result = await middleware.acompact_state(state, Runtime(context={}), force=True, raise_on_failure=True)
        if result is None or "correction" not in {message.id for message in result.messages_to_summarize}:
            raise ValueError("Correction never reached the summarizer")
        state = {"messages": list(result.preserved_messages), "summary_text": result.summary_text}

    transport.stage = "lead"
    snapshot = ParentContextSnapshot.from_state(state)
    if snapshot is None:
        raise ValueError("Empty parent history")
    response = await transport.model.bind_tools([task_tool], tool_choice="task").ainvoke([SystemMessage(content=LEAD), snapshot.to_message()])
    if len(response.tool_calls) != 1 or response.tool_calls[0]["name"] != "task":
        raise ValueError("Expected a single task")
    dispatch = response.tool_calls[0]["args"]
    task_tool.tool_call_schema.model_validate(dispatch)
    if dispatch.get("context_mode", "isolated") != "isolated" or dispatch.get("subagent_type") != "general-purpose":
        raise ValueError("Unexpected dispatch mode")
    return dispatch["prompt"]


async def worker(prompt, provider, transport, seed, job, calls):
    from deerflow.config.app_config import AppConfig
    from deerflow.extensions.registry import ExtensionRegistry
    from deerflow.subagents.config import SubagentConfig
    from deerflow.subagents.executor import SubagentExecutor

    @tool
    async def inspect_module(filename: str) -> str:
        """Read the assigned Python module by basename and return its byte and line counts."""
        calls.append(filename)
        if filename not in MODULES:
            return "Unknown module. Supply only the assigned basename."
        return json.dumps(await asyncio.to_thread(measure, filename))

    transport.stage = "worker"
    base_url, key, model = provider
    profile = {
        "name": "handoff",
        "use": "langchain_openai:ChatOpenAI",
        "model": model,
        "base_url": base_url,
        "api_key": key or "unused",
        "http_async_client": transport.client,
        "disable_streaming": True,
        "seed": seed,
        "max_tokens": CONFIG["max_tokens"],
        "max_retries": CONFIG["max_retries"],
        "temperature": CONFIG["temperature"],
    }
    app = AppConfig.model_validate(
        {
            "models": [profile],
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "authorization": {"enabled": False},
            "skills": {"deferred_discovery": False},
            "tool_search": {"enabled": False},
            "verification": {"receipts_enabled": False},
            "summarization": {"enabled": False},
            "memory": {"enabled": False},
        }
    )
    executor = SubagentExecutor(
        config=SubagentConfig(name="handoff", description="Module reviewer", system_prompt=WORKER, tools=["inspect_module"], skills=[], model="handoff", max_turns=5),
        tools=[inspect_module],
        app_config=app,
        thread_id=job,
        run_id=job,
        user_id="reviewer",
        extensions=ExtensionRegistry().build(),
    )
    return await asyncio.wait_for(executor._aexecute(prompt), timeout=180)


def job_id(current: str, arm: str, repetition: int) -> str:
    return f"{Path(current).stem}-{arm}-{repetition}"


async def trial(messages, compact, provider, old, current, repetition):
    arm = "compact" if compact else "full"
    seed = CONFIG["seed"] + repetition
    job = job_id(current, arm, repetition)
    transport = Transport(*provider, CONFIG, seed)
    calls = []
    row = {"case": current, "arm": arm, "repetition": repetition, "seed": seed, "passed": False}
    start = time.perf_counter()
    try:
        prompt = await delegate(messages, compact, transport)
        row["correct_dispatch"] = matches_dispatch(prompt, current)
        result = await worker(prompt, provider, transport, seed, job, calls)
        row["correct_answer"] = matches(result.result or "", current)
        row["status"] = result.status.value
        row["stop_reason"] = result.stop_reason
        row["passed"] = row["correct_dispatch"] and calls == [current] and row["correct_answer"] and row["status"] == "completed" and not result.stop_reason
    except Exception as exc:
        # Keep failed pairs in the denominator without logging provider payloads.
        row["error_type"] = type(exc).__name__
        row["failed_stage"] = transport.stage
    finally:
        row["seconds"] = time.perf_counter() - start
        await transport.client.aclose()
    row["tool_calls"] = len(calls)
    row["repeat_calls"] = len(calls) - len(set(calls))
    row["stale_calls"] = calls.count(old)
    row["correct_calls"] = calls.count(current)
    row["usage"] = usage(transport.calls)
    row["stages"] = {stage: usage([c for c in transport.calls if c["stage"] == stage]) for stage in ("summary", "lead", "worker")}
    return row


def mean_tokens(group):
    if not group or not all(r["usage"]["requests"] > 0 and r["usage"]["complete"] for r in group):
        return None
    return statistics.mean(r["usage"]["total_tokens"] for r in group)


def summarize_pairs(rows):
    summary = {}
    for arm in ("full", "compact"):
        group = [r for r in rows if r["arm"] == arm]
        summary[arm] = {
            "runs": len(group),
            "passed": sum(r["passed"] for r in group),
            "correct_dispatch": sum(bool(r.get("correct_dispatch")) for r in group),
            "correct_answer": sum(bool(r.get("correct_answer")) for r in group),
            "errors": sum("error_type" in r or r.get("status") == "failed" for r in group),
            "tool_calls": sum(r["tool_calls"] for r in group),
            "repeat_calls": sum(r["repeat_calls"] for r in group),
            "stale_calls": sum(r["stale_calls"] for r in group),
            "mean_tokens": mean_tokens(group),
            "mean_seconds": statistics.mean(r["seconds"] for r in group),
        }
    return summary


async def run(output, repetitions):
    provider = tuple(os.environ.get(f"CONTEXT_SNAPSHOT_{key}", "").strip() for key in ("BASE_URL", "API_KEY", "MODEL"))
    if not provider[0] or not provider[2] or repetitions < 1:
        raise ValueError("Set CONTEXT_SNAPSHOT_BASE_URL and CONTEXT_SNAPSHOT_MODEL and use at least one repetition")
    output.mkdir(parents=True, exist_ok=False)
    (output / ".gitignore").write_text("*\n", encoding="utf-8")
    os.environ.update(DEER_FLOW_HOME=str(output / "runtime"), LANGCHAIN_TRACING_V2="false", LANGSMITH_TRACING="false")
    paths = [Path(__file__), ROOT / "runner.py", ROOT / "report.py", *(SOURCE / name for name in MODULES)]
    report = {
        "config": CONFIG,
        "model": provider[2],
        "repetitions": repetitions,
        "clock": "perf_counter",
        "arms": {"full": "unchanged history", "compact": "force one summary, retain the final request"},
        "manifest": MODULES,
        "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip(),
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=REPO)),
        "sha256": {path.relative_to(REPO).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths},
        "rows": [],
    }
    for rep in range(repetitions):
        for index, current in enumerate(MODULES):
            old = MODULES[index - 1]
            messages = await asyncio.to_thread(history, output / f"{rep}-{index}", old, current)
            for compact in (False, True) if (rep + index) % 2 == 0 else (True, False):
                row = await trial(messages, compact, provider, old, current, rep)
                report["rows"].append(row)
                print(current, rep, row["arm"], row["passed"], row.get("error_type", ""), flush=True)
    report["summary"] = summarize_pairs(report["rows"])
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return all(row["passed"] for row in report["rows"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=1)
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(run(args.output_dir.resolve(), args.repetitions)) else 1)
