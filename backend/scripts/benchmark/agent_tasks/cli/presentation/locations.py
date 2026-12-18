"""Where each stage keeps its files, and the command that continues from them.

An ordinary output directory holds the plan, the trials, the grades and the
report together. An archive keeps them apart: ``designs/<design-id>``,
``runs/<design-id>``, ``grades/<grade-id>`` and ``reports/<report-id>``. An
archived run has three identifiers: its directory is named by the design, its
plan holds the execution ID, and its archive event has an ID of its own.

Every summary takes its paths and its next command from here, so that both
layouts follow one rule. A display may shorten an ID with ``short``. A command
to copy always has the full ID and shell-quoted paths.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from ...core.bundle import EXPERIMENT_FILE, GRADES_FILE, REPORT_JSON_FILE, REPORT_MD_FILE

_ID = re.compile(r"[a-f0-9]{32}")


def is_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def short(identifier: str | None) -> str:
    """The first eight characters of an archive ID, for a display only."""
    return identifier[:8] if is_id(identifier) else "?"


def _quote(path: Path) -> str:
    return shlex.quote(str(path))


@dataclass(frozen=True)
class Locations:
    """The files of one experiment, in an ordinary output directory (``out``) or in an archive (``root``)."""

    out: Path | None = None
    root: Path | None = None
    design_id: str | None = None
    grade_id: str | None = None
    report_id: str | None = None

    @classmethod
    def detect(cls, directory: Path) -> Locations:
        """The layout ``directory`` belongs to: ``ROOT/runs/<design-id>`` of an archive, or an ordinary output directory.

        An archive is one whose index names this design. A stray ``index.json``
        beside an ordinary ``runs/<id>`` directory does not make it one. With a
        missing or damaged index the directory counts as ordinary here; the
        grade and report of core still refuse evidence that a batch froze.
        """
        from ...core.archive import holds

        parent = directory.parent
        archived = parent.name == "runs" and is_id(directory.name) and holds(parent.parent, directory.name)
        return cls(root=parent.parent, design_id=directory.name) if archived else cls(out=directory)

    @property
    def archived(self) -> bool:
        return self.root is not None

    def _section(self, section: str, identifier: str | None) -> Path | None:
        if self.root is None:
            return self.out
        return self.root / section / identifier if is_id(identifier) else None

    @property
    def design(self) -> Path | None:
        return self._section("designs", self.design_id)

    @property
    def run(self) -> Path | None:
        return self._section("runs", self.design_id)

    @property
    def grade(self) -> Path | None:
        return self._section("grades", self.grade_id)

    @property
    def report(self) -> Path | None:
        return self._section("reports", self.report_id)

    @property
    def index(self) -> Path | None:
        return self.root / "index.md" if self.root is not None else None

    @staticmethod
    def _file(directory: Path | None, name: str) -> Path | None:
        return directory / name if directory is not None else None

    @property
    def plan_file(self) -> Path | None:
        return self._file(self.design, EXPERIMENT_FILE)

    @property
    def grades_file(self) -> Path | None:
        return self._file(self.grade, GRADES_FILE)

    @property
    def report_markdown(self) -> Path | None:
        return self._file(self.report, REPORT_MD_FILE)

    @property
    def report_json(self) -> Path | None:
        return self._file(self.report, REPORT_JSON_FILE)

    # The arguments after ``python -m scripts.benchmark.agent_tasks``. ``None``
    # means that this layout has no such step from here: say so, and never
    # print a command that the CLI would refuse.

    def run_command(self, experiment: str, *, live: bool = False) -> str | None:
        flag = " --live" if live else ""
        if self.root is None:
            return f"run {shlex.quote(experiment)}{flag} --out NEW_DIR"
        design = self.design
        return f"run {shlex.quote(experiment)} --from-plan {_quote(design)}{flag}" if design is not None else None

    def grade_command(self, tasks: Path | None = None) -> str | None:
        """Grade the run; ``tasks`` repeats a grader override, so that following the command never switches the grader."""
        run = self.run
        if run is None:
            return None
        command = f"grade {_quote(run)}" if self.root is None else f"grade {_quote(run)} --archive {_quote(self.root)}"
        return command + f" --tasks {_quote(tasks)}" if tasks is not None else command

    def report_command(self) -> str | None:
        """Write a report: of the grades in an ordinary directory, or a new version from ``grade_id`` in an archive."""
        run = self.run
        if run is None:
            return None
        if self.root is None:
            return f"report {_quote(run)}"
        return f"report {_quote(run)} --archive {_quote(self.root)} --grade-id {self.grade_id}" if is_id(self.grade_id) else None
