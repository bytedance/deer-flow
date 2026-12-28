"""Offline checks of the extension compat watch script.

``scripts/validate_extension_compat.py`` consumes the registry's compatibility
report. These tests exercise the real script's report validation, entry
classification and issue reconciliation with a stubbed GitHub client and a
controlled clock; no network and no GitHub API calls.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "validate_extension_compat.py"
spec = importlib.util.spec_from_file_location("extension_compat_watch_script", SCRIPT)
assert spec is not None and spec.loader is not None
watcher = importlib.util.module_from_spec(spec)
# dataclasses resolves string annotations through sys.modules by module name.
sys.modules["extension_compat_watch_script"] = watcher
spec.loader.exec_module(watcher)

NOW = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.UTC)


def report(results, *, generated_at="2026-12-23T07:49:40.962Z", full_run=True, schema_version=1, run_id=51279016633):
    return json.dumps(
        {
            "full_run": full_run,
            "schema_version": schema_version,
            "generated_at": generated_at,
            "run_id": run_id,
            "results": results,
        }
    ).encode("utf-8")


def entry(package="deerflow-extension-anysearch", status="passed", required=True, **overrides):
    raw = {
        "package": package,
        "version": "0.1.0",
        "host_version": "2.2.0",
        "host_ref": "58fc5bd",
        "required": required,
        "status": status,
        "ci_url": "https://github.com/deer-flow/deer-flow-registry/actions/runs/1/job/1",
    }
    raw.update(overrides)
    return raw


class StubGitHub:
    """Records issue mutations; feeds back a canned listing and comments."""

    def __init__(self, *, issues=(), comments=None):
        self.issues = [dict(issue) for issue in issues]
        self.comments = comments if comments is not None else {issue["number"]: [] for issue in self.issues}
        self.calls = []
        self.created_bodies = {}

    def ensure_label(self, name):
        self.calls.append(("ensure_label", name))

    def list_open_issues(self, label):
        self.calls.append(("list", label))
        return self.issues

    def create_issue(self, title, body, label):
        self.calls.append(("create", title))
        number = 100 + len(self.calls)
        self.issues.append({"number": number, "title": title})
        self.comments[number] = []
        self.created_bodies[number] = body
        return number

    def last_comment(self, number):
        self.comments.setdefault(number, [])
        return self.comments[number][-1] if self.comments[number] else None

    def add_comment(self, number, body):
        self.calls.append(("comment", number))
        self.comments.setdefault(number, []).append(body)

    def close_issue(self, number, comment):
        self.calls.append(("close", number))
        self.calls.append(("comment", number))
        self.comments.setdefault(number, []).append(comment)
        self.issues = [issue for issue in self.issues if issue["number"] != number]


def validate(data, *, now=NOW, max_age_hours=48.0):
    return watcher.validate_report(data, now=now, max_age_hours=max_age_hours)


# ── Report validation: the report must be trusted before it is consumed ──────


def test_valid_report_with_regressions_is_accepted():
    parsed, entries = validate(report([entry(), entry(status="failed", host_version="2.3.0-dev")]))
    assert parsed["run_id"] == 51279016633
    assert [e.status for e in entries] == ["passed", "failed"]


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"\xff\xfe",
        json.dumps([1, 2]).encode(),
    ],
)
def test_malformed_report_is_rejected(data):
    with pytest.raises(watcher.ReportError):
        validate(data)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"schema_version": 2},
        {"full_run": False},
        {"run_id": None},
    ],
)
def test_partial_or_unknown_schema_report_is_rejected(kwargs):
    with pytest.raises(watcher.ReportError):
        validate(report([entry()], **kwargs))


def test_stale_report_is_rejected():
    with pytest.raises(watcher.ReportError, match="stale"):
        validate(report([entry()], generated_at="2026-12-20T00:00:00Z"))


def test_freshness_budget_is_configurable():
    stale = report([entry()], generated_at="2026-12-22T11:00:00Z")
    with pytest.raises(watcher.ReportError):
        validate(stale, max_age_hours=24.0)
    validate(stale, max_age_hours=72.0)


def test_exactly_at_budget_is_not_stale():
    boundary = report([entry()], generated_at="2026-12-21T12:00:00Z")  # exactly 48h before NOW
    validate(boundary)
    with pytest.raises(watcher.ReportError):
        validate(boundary, max_age_hours=47.5)


def test_generated_at_without_timezone_is_rejected():
    with pytest.raises(watcher.ReportError, match="timezone"):
        validate(report([entry()], generated_at="2026-12-23T07:49:40"))


@pytest.mark.parametrize(
    "raw",
    [
        "a string",
        {},
        {**entry(), "status": None},
        {**entry(), "required": "yes"},
        {**entry(), "status": "exploded"},
        {**entry(), "ci_url": ""},
        entry(status="failed", ci_url=None),
        entry(status="setup_failed", ci_url=None),
        entry(status="not_applicable", ci_url=None),
        entry(status="missing", ci_url=""),
        {key: value for key, value in entry(status="missing").items() if key != "ci_url"},
    ],
)
def test_invalid_entries_are_rejected(raw):
    with pytest.raises(watcher.ReportError):
        validate(report([raw]))


@pytest.mark.parametrize("applicable", [True, "false", None])
def test_not_applicable_rejects_explicit_contradictory_applicability(applicable):
    with pytest.raises(watcher.ReportError, match="applicable"):
        validate(report([entry(status="not_applicable", applicable=applicable)]))


@pytest.mark.parametrize("applicable", [False, "true", 1, None])
def test_passed_rejects_explicit_non_true_applicability(applicable):
    with pytest.raises(watcher.ReportError, match="applicable"):
        validate(report([entry(status="passed", applicable=applicable)]))


def test_passed_accepts_true_or_absent_applicability():
    _, rows = validate(report([entry(status="passed", applicable=True), entry(status="passed")]))
    assert [row.status for row in rows] == ["passed", "passed"]


def test_contradictory_passed_row_rejected_before_github_writes(monkeypatch):
    # An already-open regression must not be closed just because both rows
    # say passed when one explicitly describes an inapplicable host.
    github = StubGitHub(issues=[{"number": 42, "title": "[compat] deerflow-extension-anysearch @ 2.3.0-dev"}])

    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz):
            return NOW.astimezone(tz)

    rows = [
        entry(status="passed", applicable=True, host_version="2.3.0-dev", host_ref="aaa111"),
        entry(status="passed", applicable=False, host_version="2.3.0-dev", host_ref="bbb222"),
    ]
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "test/repo")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(watcher, "dt", SimpleNamespace(datetime=FrozenDateTime, timedelta=dt.timedelta, UTC=dt.UTC))
    monkeypatch.setattr(watcher, "fetch_report", lambda url: report(rows))
    monkeypatch.setattr(watcher.sys, "argv", ["prog"])
    monkeypatch.setattr(watcher, "GitHub", lambda repo, token: github)
    assert watcher.main() == 1
    assert github.calls == []
    assert [issue["number"] for issue in github.issues] == [42]


def test_not_applicable_accepts_false_or_absent_applicability():
    _, entries = validate(report([entry(status="not_applicable", applicable=False), entry(status="not_applicable")]))
    assert [row.status for row in entries] == ["not_applicable", "not_applicable"]


def test_entry_without_optional_fields_uses_defaults():
    raw = entry()
    del raw["version"]
    del raw["host_ref"]
    _, entries = validate(report([raw]))
    assert entries[0].version == "unknown"
    assert entries[0].host_ref == "unknown"


def test_fetch_failure_is_a_report_error(monkeypatch):
    def boom(url, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(watcher.urllib.request, "urlopen", boom)
    with pytest.raises(watcher.ReportError, match="Cannot fetch"):
        watcher.fetch_report("https://example.invalid/report.json")


# ── Classification: regressions vs infrastructure signals ──────────────────


def test_only_required_incompatibilities_are_regressions():
    _, entries = validate(
        report(
            [
                entry(status="failed"),  # required + failed -> regression
                entry(package="p2", status="failed", required=False),  # not declared
                entry(package="p3", status="setup_failed"),  # infrastructure
                entry(package="p4", status="missing"),  # infrastructure
                entry(package="p5", status="passed"),
                entry(package="p6", status="not_applicable", applicable=False),
                entry(package="p7", status="not_applicable", required=False, applicable=False),
            ]
        )
    )
    regressions, warnings = watcher.classify(entries)
    assert [e.package for e in regressions] == ["deerflow-extension-anysearch", "p6"]
    assert {e.package for e in warnings} == {"p3", "p4"}


def test_issue_title_separates_host_lines():
    _, entries = validate(report([entry(status="failed"), entry(status="failed", host_version="2.3.0-dev")]))
    regressions, _ = watcher.classify(entries)
    assert {e.title for e in regressions} == {
        "[compat] deerflow-extension-anysearch @ 2.2.0",
        "[compat] deerflow-extension-anysearch @ 2.3.0-dev",
    }


def test_issue_body_names_the_declared_host_line_and_run():
    parsed, entries = validate(report([entry(status="failed", version="0.3.0")]))
    regressions, _ = watcher.classify(entries)
    body = watcher.issue_body(regressions, parsed, "extension-compat-regression")
    assert "`0.3.0`" in body
    assert "`2.2.0`" in body
    assert "`failed`" in body
    assert "runs/51279016633" in body
    assert "deerflow-extension-anysearch" in body
    assert "extension-compat-regression" in body


# ── Reconciliation: one issue per regression, closed on recovery ─────────────


def test_regression_opens_one_labelled_issue_and_repeat_run_updates_it():
    parsed, entries = validate(report([entry(status="failed")]))
    regressions, _ = watcher.classify(entries)
    github = StubGitHub()

    first = watcher.reconcile(github, parsed, regressions, entries, label="extension-compat-regression", dry_run=False)
    assert first["opened"] == ["[compat] deerflow-extension-anysearch @ 2.2.0"]
    assert ("create", "[compat] deerflow-extension-anysearch @ 2.2.0") in github.calls

    # Second run over the same report: the issue exists with the identical
    # comment already posted, so nothing new is written.
    body = watcher.update_comment(regressions, parsed)
    github2 = StubGitHub(
        issues=[{"number": 7, "title": "[compat] deerflow-extension-anysearch @ 2.2.0"}],
        comments={7: [body]},
    )
    parsed2, entries2 = validate(report([entry(status="failed")]))
    regressions2, _ = watcher.classify(entries2)
    second = watcher.reconcile(github2, parsed2, regressions2, entries2, label="extension-compat-regression", dry_run=False)
    assert second["opened"] == [] and second["updated"] == []
    assert github2.calls == [("list", "extension-compat-regression")]


def test_required_api_mismatch_opens_issue_and_only_pass_recovers():
    github = StubGitHub()
    title = "[compat] deerflow-extension-anysearch @ 2.2.0"
    parsed, entries = validate(report([entry(status="not_applicable", applicable=False)]))
    regressions, warnings = watcher.classify(entries)
    assert not warnings
    assert "Extension API" in watcher.issue_body(regressions, parsed, watcher.DEFAULT_LABEL)
    assert watcher.reconcile(github, parsed, regressions, entries, label=watcher.DEFAULT_LABEL, dry_run=False)["opened"] == [title]

    parsed, entries = validate(report([entry(status="passed")], run_id=2))
    regressions, _ = watcher.classify(entries)
    assert watcher.reconcile(github, parsed, regressions, entries, label=watcher.DEFAULT_LABEL, dry_run=False)["closed"] == [title]


@pytest.mark.parametrize("reverse", [False, True])
def test_same_host_version_regressions_preserve_every_commit(reverse):
    title = "[compat] deerflow-extension-anysearch @ 2.3.0-dev"
    rows = [
        entry(status="not_applicable", applicable=False, host_version="2.3.0-dev", host_ref="aaa111", ci_url="https://example.invalid/job/1"),
        entry(status="failed", applicable=True, host_version="2.3.0-dev", host_ref="bbb222", ci_url="https://example.invalid/job/2"),
    ]
    if reverse:
        rows.reverse()
    github = StubGitHub()

    def run(results, run_id):
        parsed, entries = validate(report(results, run_id=run_id))
        regressions, _ = watcher.classify(entries)
        return watcher.reconcile(github, parsed, regressions, entries, label=watcher.DEFAULT_LABEL, dry_run=False)

    def check_message(message):
        for row in rows:
            assert f"`{row['host_ref']}`" in message
            assert f"`{row['status']}`" in message
            assert row["ci_url"] in message

    assert run(rows, 1)["opened"] == [title]
    number = github.issues[0]["number"]
    check_message(github.created_bodies[number])
    assert run(rows, 2)["updated"] == [title]
    check_message(github.comments[number][-1])
    assert run(list(reversed(rows)), 2)["unchanged"] == [title]
    assert github.issues == [{"number": number, "title": title}]
    assert len(github.comments[number]) == 1


@pytest.mark.parametrize("before,after", [("failed", "not_applicable"), ("not_applicable", "failed")])
def test_status_transition_updates_existing_issue_with_current_explanation(before, after):
    github = StubGitHub()
    title = "[compat] deerflow-extension-anysearch @ 2.2.0"

    def run(status, run_id):
        parsed, entries = validate(report([entry(status=status, applicable=status != "not_applicable")], run_id=run_id))
        regressions, _ = watcher.classify(entries)
        return watcher.reconcile(github, parsed, regressions, entries, label=watcher.DEFAULT_LABEL, dry_run=False)

    assert run(before, 1)["opened"] == [title]
    number = github.issues[0]["number"]
    assert run(after, 2)["updated"] == [title]
    body = github.comments[number][-1]
    assert "Current result" in body
    assert f"`{after}`" in body
    assert ("Integration was not run." in body) == (after == "not_applicable")
    assert github.issues == [{"number": number, "title": title}]


def test_optional_api_mismatch_is_informational_not_an_issue(tmp_path, monkeypatch):
    parsed, entries = validate(report([entry(status="not_applicable", required=False, applicable=False)]))
    regressions, warnings = watcher.classify(entries)
    assert not regressions and not warnings
    github = StubGitHub()
    actions = watcher.reconcile(github, parsed, regressions, entries, label=watcher.DEFAULT_LABEL, dry_run=False)
    assert actions["opened"] == []
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    summary = watcher.write_summary(parsed, regressions, warnings, actions, not_applicable=entries)
    assert "Optional host API mismatches" in summary
    assert "not_applicable" in summary
    assert "0 infrastructure warning(s)" in summary


def test_identical_comment_is_not_reposted_on_manual_rerun():
    parsed, entries = validate(report([entry(status="failed")]))
    regressions, _ = watcher.classify(entries)
    body = watcher.update_comment(regressions, parsed)
    github = StubGitHub(
        issues=[{"number": 7, "title": "[compat] deerflow-extension-anysearch @ 2.2.0"}],
        comments={7: [body]},
    )
    actions = watcher.reconcile(github, parsed, regressions, entries, label="extension-compat-regression", dry_run=False)
    assert actions["unchanged"] == ["[compat] deerflow-extension-anysearch @ 2.2.0"]
    assert ("comment", 7) not in github.calls


@pytest.mark.parametrize(
    "intermediate",
    [
        pytest.param([entry(status="setup_failed")], id="setup_failed"),
        pytest.param([entry(status="missing", ci_url=None)], id="missing"),
        pytest.param([entry(status="failed", required=False)], id="non_required_failure"),
        pytest.param([entry(status="not_applicable", required=False, applicable=False)], id="optional_api_mismatch"),
        pytest.param([entry(status="setup_failed", host_ref="main"), entry(status="passed", host_ref="v2.2.0")], id="same_version_different_refs"),
    ],
)
def test_unconfirmed_recovery_keeps_original_issue_for_next_failure(intermediate):
    github = StubGitHub()
    title = "[compat] deerflow-extension-anysearch @ 2.2.0"

    def run(run_id, results):
        parsed, entries = validate(report(results, run_id=run_id))
        regressions, _ = watcher.classify(entries)
        return watcher.reconcile(github, parsed, regressions, entries, label=watcher.DEFAULT_LABEL, dry_run=False)

    assert run(1, [entry(status="failed")])["opened"] == [title]
    number = github.issues[0]["number"]
    assert run(2, intermediate)["unchanged"] == [title]
    assert github.comments[number] == []
    assert run(3, [entry(status="failed")])["updated"] == [title]
    assert github.issues == [{"number": number, "title": title}]
    assert ("comment", number) in github.calls


def test_recovered_regression_is_closed_with_recovery_comment():
    # An open tracking issue exists for a pair that now reports passed.
    recovered, recovered_entries = validate(report([entry(status="passed")]))
    github2 = StubGitHub(issues=[{"number": 7, "title": "[compat] deerflow-extension-anysearch @ 2.2.0"}])
    actions = watcher.reconcile(github2, recovered, [], recovered_entries, label="extension-compat-regression", dry_run=False)
    assert actions["closed"] == ["[compat] deerflow-extension-anysearch @ 2.2.0"]
    assert ("close", 7) in github2.calls
    assert any("`passed`" in comment for comment in github2.comments[7])


def test_package_absent_from_report_is_closed_with_absence_comment():
    parsed, entries = validate(report([]))
    github = StubGitHub(issues=[{"number": 7, "title": "[compat] deerflow-extension-anysearch @ 2.2.0"}])
    actions = watcher.reconcile(github, parsed, [], entries, label="extension-compat-regression", dry_run=False)
    assert actions["closed"] == ["[compat] deerflow-extension-anysearch @ 2.2.0"]
    assert any("no longer contains an entry" in comment for comment in github.comments[7])


def test_infrastructure_warnings_never_open_issues():
    parsed, entries = validate(report([entry(status="setup_failed"), entry(package="p4", status="missing")]))
    regressions, warnings = watcher.classify(entries)
    assert regressions == []
    github = StubGitHub()
    actions = watcher.reconcile(github, parsed, regressions, entries, label="extension-compat-regression", dry_run=False)
    assert actions["opened"] == []
    assert not [call for call in github.calls if call[0] == "create"]
    assert warnings  # they reach the summary instead, asserted below


def test_summary_lists_regressions_and_warnings(tmp_path, monkeypatch):
    parsed, entries = validate(report([entry(status="failed"), entry(package="p3", status="setup_failed")]))
    regressions, warnings = watcher.classify(entries)
    summary_path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    summary = watcher.write_summary(parsed, regressions, warnings, {"opened": ["a"], "updated": [], "closed": [], "unchanged": []})
    assert "`failed`" in summary and "setup_failed" in summary
    written = summary_path.read_text(encoding="utf-8")
    assert "Extension compatibility report" in written
    assert "51279016633" in written


def test_empty_report_url_env_falls_back_to_default(monkeypatch):
    seen_urls = []

    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    def fake_fetch(url, timeout=30.0):
        seen_urls.append(url)
        return report([entry()])

    monkeypatch.setenv("REPORT_URL", "")
    monkeypatch.setattr(watcher.dt, "datetime", FrozenDateTime)
    monkeypatch.setattr(watcher, "fetch_report", fake_fetch)
    monkeypatch.setattr(watcher.sys, "argv", ["prog", "--dry-run"])
    assert watcher.main() == 0
    assert seen_urls == [watcher.DEFAULT_REPORT_URL]


def test_dry_run_performs_no_mutation():
    parsed, entries = validate(report([entry(status="failed")]))
    regressions, _ = watcher.classify(entries)
    github = StubGitHub()
    actions = watcher.reconcile(github, parsed, regressions, entries, label="extension-compat-regression", dry_run=True)
    assert actions["opened"] == ["[compat] deerflow-extension-anysearch @ 2.2.0"]
    assert github.calls == []  # not even the listing happens on a dry run


@pytest.mark.parametrize("result", [entry(), entry(status="not_applicable", required=False, applicable=False)])
def test_stream_encoding_is_guarded(monkeypatch, result):
    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz):
            return NOW.astimezone(tz)

    class Narrow:
        kwargs = None

        def reconfigure(self, **kwargs):
            self.kwargs = kwargs

        def write(self, text):
            return len(text)

    stdout, stderr = Narrow(), Narrow()
    # Keep the fixed report fresh in main() without changing the process-wide clock.
    monkeypatch.setattr(watcher, "dt", SimpleNamespace(datetime=FrozenDateTime, timedelta=dt.timedelta, UTC=dt.UTC))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(watcher.sys, "stdout", stdout)
    monkeypatch.setattr(watcher.sys, "stderr", stderr)
    monkeypatch.setattr(watcher, "fetch_report", lambda url, timeout=30.0: report([result]))
    monkeypatch.setattr(watcher.sys, "argv", ["prog", "--dry-run"])
    assert watcher.main() == 0
    assert stdout.kwargs == stderr.kwargs == {"encoding": "utf-8", "errors": "backslashreplace"}
