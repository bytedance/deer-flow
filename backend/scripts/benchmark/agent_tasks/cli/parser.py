"""Arguments and command routing for the agent task evals."""

import argparse
from pathlib import Path

from . import commands


def _output_directory(value: str) -> Path:
    """An absolute path. A trial process runs in its own directory, where a relative path would name another place."""
    return Path(value).resolve()


GRADE_EPILOG = """examples:
  grade DIR              verdicts by arm and up to five failed or unscored trials
  grade DIR --verbose    every failed or unscored trial with its failed check IDs and kinds
  grade DIR --json       the summary as one JSON document
  grade DIR --tasks T    grade with the tasks in T, for checks fixed after the run

archived run (ROOT/runs/ID):
  grade RUN --archive ROOT            append a new grade version; earlier versions stay
  grade RUN --archive ROOT --verbose  the same, with every failed or unscored trial
  grade RUN --archive ROOT --json     {"archive": ROOT, "events": [...]}, the archive events
  An ordinary grade of an archived run is refused. To read a grade without
  grading again, open ROOT/grades/ID/grades.jsonl.

exit codes:
  0    grades.jsonl was written, whatever the verdicts
  1    failed while reading the evidence or writing grades.jsonl
  2    wrong input: DIR is not a directory or holds no trial, --tasks is not a
       directory, or experiment.json cannot be read as a plan; nothing was written
  130  interrupted; the message says whether grades.jsonl was written
"""

REPORT_EPILOG = """examples:
  report DIR              summary of the comparison and every caveat
  report DIR --verbose    the summary with the per-task comparison, excluded pairs and rejected rows
  report DIR --markdown   the text of report.md
  report DIR --json       the text of report.json

archived run (ROOT/runs/ID), from one grade version:
  report RUN --archive ROOT --grade-id G             publish a new report version
  report RUN --archive ROOT --grade-id G --verbose   the same, with the extended summary
  report RUN --archive ROOT --grade-id G --markdown  the report.md that this call published
  report RUN --archive ROOT --grade-id G --json      {"archive": ROOT, "events": [...]}
  Each call publishes a new version; earlier versions stay as they are.
  To read a report without writing one, open ROOT/reports/ID/report.md.

exit codes:
  0    report.json and report.md were written
  1    failed while reading or writing, a permission error on grades.jsonl or on
       the report files included, or a figure too large to compute
  2    wrong input: DIR is not a directory, it has no grades.jsonl, a grade row is
       not a valid record, or experiment.json cannot be read as a plan (for any
       reason, a permission error included); nothing was written
  130  interrupted; the message says what state report.json and report.md are in
"""


EXPERIMENT_HELP = "A built-in name, a YAML file using built-in tasks, or a directory with experiment.yaml and local tasks/ and scripted/"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m scripts.benchmark.agent_tasks", description="End-to-end lead-agent task evals with paired arms.")
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="Preview the experiment without calling a model", description="Compare the assembled agents and preview the trial count without calling a model. Progress goes to stderr.")
    plan.add_argument("experiment", help=EXPERIMENT_HELP)
    plan.add_argument("--json", action="store_true", help="Print the full plan as JSON without progress messages; with --archive, the archive events instead")
    plan_output = plan.add_mutually_exclusive_group()
    plan_output.add_argument("--archive", type=_output_directory, help="Freeze this design in a versioned archive, as a design that runs once")
    plan.add_argument("--batch", choices=("smoke", "pilot", "formal"), help="Required with --archive")
    plan_output.add_argument("--out", type=_output_directory, default=None, help="Also write experiment.json and the arm records here")
    plan.set_defaults(handler=commands.plan)

    run = sub.add_parser(
        "run",
        help="Plan, run trials through the Gateway and collect evidence",
        description="Build a fresh plan and run each trial through a real Gateway. Follow progress on stderr and read the execution summary on stdout. Use grade afterwards to check task outcomes.",
    )
    run.add_argument("experiment", help=EXPERIMENT_HELP)
    destination = run.add_mutually_exclusive_group(required=True)
    destination.add_argument("--from-plan", type=_output_directory, metavar="DESIGN", help="Execute a frozen design once, without assembling another")
    destination.add_argument("--out", type=_output_directory, metavar="DIR", help="New or empty directory for the plan and trial evidence")
    run.add_argument("--json", action="store_true", help="Print one JSON execution summary without progress messages; with --from-plan, the archive events instead")
    run.add_argument("--live", action="store_true", help="Allow calls to a model provider (charges may apply)")
    run.set_defaults(handler=commands.run)

    grade = sub.add_parser(
        "grade",
        help="Grade collected evidence; no Gateway and no model call",
        description="Verify and grade collected trials offline. Follow progress on stderr and read verdicts on stdout.",
        epilog=GRADE_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    grade.add_argument("out", type=_output_directory, metavar="DIR", help="The output directory of a run")
    modes = grade.add_mutually_exclusive_group()
    modes.add_argument("--json", action="store_true", help="Print one JSON summary without progress messages; with --archive, the archive events instead")
    modes.add_argument("--verbose", action="store_true", help="List every failed or unscored trial, its failed check IDs and kinds, and changed grader digests")
    grade.add_argument(
        "--tasks",
        type=_output_directory,
        default=None,
        metavar="DIR",
        help="Grade with the tasks in DIR and not with the copies the plan staged, for a run whose checks were fixed afterwards; the report says so",
    )
    grade.set_defaults(handler=commands.grade)

    report = sub.add_parser(
        "report",
        help="Compare the arms from grades.jsonl; no Gateway and no model call",
        description=("Pair the graded trials by task and repetition, compare the arms over the included\npairs, and write report.json and report.md into DIR. Follow progress on stderr and\nread a one-screen summary on stdout."),
        epilog=REPORT_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    report.add_argument("out", type=_output_directory, metavar="DIR", help="The output directory of a run, after grade")
    output = report.add_mutually_exclusive_group()
    output.add_argument("--verbose", action="store_true", help="Extend the summary: per-task comparison, every excluded pair and the rejected grade rows")
    output.add_argument("--markdown", action="store_true", help="Print report.md without progress messages (the former default output); with --archive, the version this call published")
    output.add_argument("--json", action="store_true", help="Print report.json as written, without progress messages; with --archive, the archive events instead")
    report.set_defaults(handler=commands.report)

    validate = sub.add_parser("validate-tasks", help="Run each task's checks over its reference and negative trees")
    validate.add_argument("tasks", nargs="*", help="Task ids; every task when omitted")
    validate.add_argument("--experiment", help=EXPERIMENT_HELP)
    validate.set_defaults(handler=commands.validate_tasks)
    grade.add_argument("--archive", type=_output_directory, metavar="ROOT", help="Append a new grade version of this archived run (ROOT/runs/ID) to its archive")
    report.add_argument("--archive", type=_output_directory, metavar="ROOT", help="Publish a new report version of one grade of this archived run")
    report.add_argument("--grade-id", metavar="ID", help="Required with --archive: the grade version to report")
    pipeline = sub.add_parser(
        "pipeline",
        help="Validate, freeze, execute, grade and report one new batch",
        description=(
            "Validate the tasks, freeze a design, execute it once, grade and report it in a versioned archive. "
            "Follow progress on stderr; read each stage's summary, the flow and the next step on stdout. "
            "A failed stage skips the stages after it."
        ),
    )
    pipeline.add_argument("experiment", help=EXPERIMENT_HELP)
    pipeline.add_argument("--archive", type=_output_directory, metavar="ROOT", required=True, help="A new directory, or an archive outside the benchmark")
    pipeline.add_argument("--batch", choices=("smoke", "pilot", "formal"), required=True)
    pipeline.add_argument("--live", action="store_true", help="Explicitly permit provider calls in this batch")
    pipeline.add_argument("--json", action="store_true", help='Print {"archive": ROOT, "events": [...]} without progress messages')
    pipeline.set_defaults(handler=commands.archived)
    return parser
