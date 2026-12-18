"""Run one isolated Gateway worker.

The parent launches this module through the agent_tasks.trial entry point.
A trial drives a real Gateway via Starlette's TestClient, collects the
evidence and exits. An assembly worker stops before any model invocation.
The Gateway and harness keep process-wide state, so each worker runs once.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

from ..core.bundle import (
    EVENTS_FILE,
    RUNS_FILE,
    STATE_FILE,
    TRIAL_FILE,
    USER_DATA_DIR,
    USER_DATA_MANIFEST_FILE,
    TrialError,
    TrialRecord,
    TrialStatus,
    read_json,
    user_data_manifest,
    write_json,
    write_jsonl,
)
from ..core.config import BACKEND_DIR, redact, redaction_values
from ..core.environment import FrozenEnvironment
from ..core.evidence import CompactionSources, TrialIdentity, canonical_sha256, compaction_sources, evidence_plan_from
from ..core.materials.harness import SUBJECT_FILE, Identity
from ..core.spec import Budget
from ..core.turns import TurnPlan, verify_turns
from . import collector, worker
from .assembly import Captured, MountedObservers, assemble_main, assembly_fingerprint, assembly_verdict, capture_descriptors, check_app_observers, check_pins, descriptor_dict, write_assembly
from .gateway import Gateway, TrialProgress, run_turns, upload_seeds
from .worker import BUDGET_FROM_RUN_ENV, INPUT_FILE, inject_fault, now_utc

USER_DATA_PARTS = ("uploads", "workspace", "outputs")


def _copy_user_data(source: Path, target: Path) -> None:
    """Copy the thread's user data without following symbolic links.

    A link is never copied, and the trial log names each one: following it
    could copy a host file into the evidence. A link whose target lies inside
    the user data is skipped too, because the grader reads the files the agent
    wrote, and a link is not one.
    """
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)

    def skip_links(directory: str, names: list[str]) -> set[str]:
        links = {name for name in names if os.path.islink(os.path.join(directory, name))}
        for name in sorted(links):
            print(f"agent-tasks: skipped symbolic link {os.path.join(directory, name)}", file=sys.stderr, flush=True)
        return links

    for part in USER_DATA_PARTS:
        if (source / part).is_symlink():
            skip_links(str(source), [part])
            (target / part).mkdir()
        elif (source / part).is_dir():
            shutil.copytree(source / part, target / part, ignore=skip_links)
        else:
            (target / part).mkdir()


def _trial_main(directory: Path) -> int:
    inputs = read_json(directory / INPUT_FILE)
    budget = Budget.model_validate(inputs["budget"])
    started = float(inputs["started_monotonic"])
    deadline = time.monotonic() + max(0.0, budget.wall_seconds - max(0.0, time.monotonic() - started))
    values = redaction_values(inputs.get("redact_names") or [])
    progress = TrialProgress(directory)
    status: TrialStatus = "completed"
    error: TrialError | None = None
    captured = Captured()
    gateway_exited = False
    sources = None

    def fail(exc: BaseException) -> None:
        """Record a harness failure.

        The first harness error stands. A failure after a timeout replaces the
        timeout, because a budget verdict needs the evidence the failure may
        have cost; the message keeps the timeout.
        """
        nonlocal status, error
        traceback.print_exc()
        if status == "harness_error":
            return
        message = str(exc)[:2000]
        if status == "timeout" and error is not None:
            message = f"{message} (after the wall budget was exceeded: {error.message})"
        status = "harness_error"
        error = TrialError(phase=progress.phase, type=type(exc).__name__, message=message)

    try:
        inject_fault("setup")
        if "source" in inputs:
            worker.check_launch(Path(inputs["source"]))
        captured = capture_descriptors()
        from starlette.testclient import TestClient

        from app.gateway.app import create_app

        with TestClient(create_app()) as client:
            check_app_observers(client.app)
            gateway = Gateway(client)
            try:
                environment = FrozenEnvironment.model_validate(inputs["environment"]) if "environment" in inputs else None
                check_pins(environment, inputs.get("container_prefix"))
                gateway.login()
                progress.thread_id = gateway.create_thread()
                progress.enter("seed")
                upload_seeds(gateway, progress.thread_id, [Path(path) for path in inputs["seed_uploads"]])
                progress.enter("run")
                if os.environ.get(BUDGET_FROM_RUN_ENV) == "1":
                    print(f"agent-tasks: {BUDGET_FROM_RUN_ENV} is set; the wall budget starts now", file=sys.stderr, flush=True)
                    deadline = time.monotonic() + budget.wall_seconds
                status, error = run_turns(gateway, progress, inputs, deadline, budget.wall_seconds)
            except Exception as exc:
                fail(exc)
            try:
                progress.enter("collect")
                if progress.thread_id is not None:
                    sources = _collect(gateway, directory, progress)
                    if inputs.get("turn_plan"):
                        verify_turns(directory, [TurnPlan.model_validate(s) for s in inputs["turn_plan"]], progress.run_ids, completed=status == "completed")
            except Exception as exc:
                fail(exc)
        # The Gateway shut down. Its wait for detached notifications is bounded
        # and it reports no outcome, so this says only that no callback can
        # still be delivered. The count is confirmed by other sources.
        gateway_exited = True
    except Exception as exc:
        fail(exc)

    if "source" in inputs and status != "harness_error":
        try:
            receipt = worker.subject_receipt(Path(inputs["source"]), Identity.model_validate(inputs["identity"]), directory)
            write_json(directory / SUBJECT_FILE, receipt)
        except Exception as exc:
            fail(exc)
    collecting = collector.active()
    if collecting:
        try:
            if status != "completed" or len(progress.run_ids) != len(inputs["turns"]):
                collecting.note_gap(collector.COMPACTION, "the trial did not complete all turns")
            collecting.close(progress.run_ids, thread_id=progress.thread_id, gateway_exited=gateway_exited, sources=sources)
            if progress.run_ids:
                collecting.require_planned_observers()
                if len(captured.lead) != len(progress.run_ids):
                    raise collector.ObserverPreflightError("not all runs assembled the planned observers")
        except Exception as exc:
            fail(exc)
    planned = inputs.get("planned_fingerprint")
    lead = [redact(descriptor_dict(descriptor), values) for descriptor in captured.lead]
    write_assembly(directory, lead, [redact(descriptor_dict(descriptor), values) for descriptor in captured.subagents], planned)
    lead_fingerprints = sorted({assembly_fingerprint(descriptor) for descriptor in lead})
    status, error = assembly_verdict(status, error, planned, lead_fingerprints, bool(progress.run_ids))
    # The model the assembly shows, in its redacted form; the input's name is the runner's own reading of the config.
    models = sorted({str(descriptor.get("effective_model")) for descriptor in lead if descriptor.get("effective_model")})
    record = TrialRecord(
        experiment=inputs["experiment"],
        execution_id=inputs["execution_id"],
        task_id=inputs["task_id"],
        arm=inputs["arm"],
        rep=inputs["rep"],
        order=inputs["order"],
        status=status,
        error=error,
        thread_id=progress.thread_id,
        run_ids=progress.run_ids,
        interaction=inputs["interaction"],
        model_name=models[0] if len(models) == 1 else inputs["model_name"],
        assembly_fingerprint=lead_fingerprints[0] if len(lead_fingerprints) == 1 else None,
        budget=budget,
        started_at=inputs["started_at"],
        finished_at=now_utc(),
        wall_seconds=round(max(0.0, time.monotonic() - started), 3),
    )
    write_json(directory / TRIAL_FILE, record)
    return 0


def _collect(gateway: Gateway, directory: Path, progress: TrialProgress) -> CompactionSources | None:
    """Write the evidence, the files first: they are what the grader needs most.

    ``state.json`` is optional in the bundle, so a failing state read is logged
    and does not fail the trial.
    """
    from deerflow.config.paths import get_paths

    thread_id = progress.thread_id
    assert thread_id is not None
    source = get_paths().sandbox_user_data_dir(thread_id, user_id=gateway.user_id)
    _copy_user_data(source, directory / USER_DATA_DIR)
    write_json(directory / USER_DATA_MANIFEST_FILE, user_data_manifest(directory / USER_DATA_DIR))
    runs = [gateway.run(thread_id, run_id) for run_id in progress.run_ids]
    write_json(directory / RUNS_FILE, runs)
    events = [event for run_id in progress.run_ids for event in gateway.events(thread_id, run_id)]
    write_jsonl(directory / EVENTS_FILE, events)
    state = None
    try:
        state = gateway.state(thread_id)
    except Exception as exc:
        print(f"agent-tasks: thread state not collected: {exc}", file=sys.stderr, flush=True)
    else:
        write_json(directory / STATE_FILE, state)
    collecting = collector.active()
    if collecting and any(entry.evidence == collector.COMPACTION for entry in collecting.plan.observed()):
        if any(run.get("status") != "success" or run.get("stop_reason") for run in runs):
            collecting.note_gap(collector.COMPACTION, "a run did not end successfully")
        if reason := _summary_journal_gap(events, progress):
            collecting.note_gap(collector.COMPACTION, reason)
        return compaction_sources(events, state)
    return None


def _summary_journal_gap(events: list[dict], progress: TrialProgress) -> str | None:
    """A failed or abandoned fold can leave a successful run with no summary.

    One completed pass may consume several scripted responses or reuse a
    cached result. Only summary_result counts passes.
    """
    pending = set()
    terminal = []
    for event in events:
        run_id = event.get("run_id")
        if run_id not in progress.run_ids or event.get("thread_id") != progress.thread_id:
            return "the journal names a different run or thread"
        kind = event.get("event_type")
        content = event.get("content")
        if kind == "run.terminal":
            terminal.append(run_id)
        elif kind == "middleware:summarize" and isinstance(content, dict) and content.get("action") == "summary_result":
            if run_id not in pending and not (content.get("changes") or {}).get("llm_call_skipped"):
                return "a compaction pass has no scripted summary receipt"
            pending.discard(run_id)
        elif (event.get("metadata") or {}).get("caller") == "middleware:summarize":
            if kind == "llm.error":
                return "the scripted summary call failed"
            if kind == "llm.ai.response":
                receipt = content.get("response_metadata", {}).get("scripted_summary") if isinstance(content, dict) else None
                if not isinstance(receipt, dict) or receipt.get("output_sha256") != canonical_sha256(content.get("content")):
                    return "the scripted summary receipt is missing or disagrees with its response"
                pending.add(run_id)
    if terminal != progress.run_ids:
        return "the journal does not confirm every completed run"
    if pending:
        return "a scripted summary response has no completed compaction pass"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One trial or one offline assembly; started by run_experiment and plan_experiment.")
    parser.add_argument("mode", choices=["trial", "assemble"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    if Path.cwd() == BACKEND_DIR:
        raise SystemExit("run from the trial home, not from backend/")
    inputs = read_json(args.directory / INPUT_FILE)
    operation = _trial_main if args.mode == "trial" else assemble_main
    evidence = evidence_plan_from(inputs.get("evidence_plan"))
    if not evidence.observers:
        return operation(args.directory)
    preview = args.mode == "assemble"
    identity = TrialIdentity(execution_id="preview", task_id=args.directory.parent.name, arm=args.directory.name, rep=1) if preview else TrialIdentity.model_validate({k: inputs[k] for k in TrialIdentity.model_fields})
    collecting = MountedObservers(None if preview else args.directory, identity, evidence, persist=not preview)
    with collector.activate(collecting):
        return operation(args.directory)


if __name__ == "__main__":
    raise SystemExit(main())
