#!/usr/bin/env python3
"""Consume the extension registry's compatibility report and manage regression issues.

The registry repository (deer-flow/deer-flow-registry) validates every released
extension package daily against two host lines — the latest stable release and
the ``main`` snapshot — and publishes the result as JSON. This script is the
consumer side in the main repository: it validates that report before trusting
it, opens one tracking issue per confirmed host regression, updates existing
issues on repeat failures, and auto-closes them when the package recovers.

Signal and channel are deliberately separate:

- The workflow step is **red only when the report cannot be trusted** — fetch or
  parse failure, an unknown ``schema_version``, a report older than the freshness
  budget (the registry publishes daily; a stale report means the publisher has
  stopped), ``full_run`` not true (a partial result must not be read as
  coverage), or an entry status outside the known vocabulary. A trusted report
  with regressions is still green, so a monitoring outage is distinguishable
  from a compatibility break.
- Regressions are carried by issues labelled ``extension-compat-regression``,
  one per package and host line, deduplicated by issue title.

An entry is a confirmed regression when the package declared support for the
host line (``required == true``) and its status is ``failed`` or
``not_applicable`` (a proven Extension API mismatch before integration).
An optional ``not_applicable`` result is informational, not a regression or a
pass. ``setup_failed`` and ``missing`` are registry infrastructure signals:
they are written to the workflow summary as warnings and leave tracking issues
untouched. Close an issue only when the pair passes or leaves the full report.

Standard library only — this runs in CI before any environment is synced.

Environment (set by the workflow):
  GITHUB_TOKEN        token with ``issues: write`` on this repository
  GITHUB_REPOSITORY   OWNER/NAME of this repository (set by GitHub Actions)
  REPORT_URL          override the report location (optional)
  GITHUB_STEP_SUMMARY workflow summary path (optional; set by GitHub Actions)

Usage:
  python scripts/validate_extension_compat.py [--report-url URL] [--max-age-hours H]
      [--dry-run] [--label NAME]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass

DEFAULT_REPORT_URL = "https://deer-flow.github.io/deer-flow-registry/compat-status.json"
DEFAULT_LABEL = "extension-compat-regression"
DEFAULT_MAX_AGE_HOURS = 48.0
SUPPORTED_SCHEMA_VERSION = 1
KNOWN_STATUSES = frozenset({"passed", "failed", "setup_failed", "missing", "not_applicable"})
API_VERSION = "2022-11-28"
REGISTRY_RUN_URL = "https://github.com/deer-flow/deer-flow-registry/actions/runs/{run_id}"


class ReportError(ValueError):
    """The report is missing, stale, partial or malformed and must not be trusted."""


class GitHubError(RuntimeError):
    """A GitHub API call failed; the issue channel is unavailable."""


@dataclass(frozen=True)
class Entry:
    package: str
    version: str
    host_version: str
    host_ref: str
    required: bool
    status: str
    ci_url: str | None

    @property
    def title(self) -> str:
        return f"[compat] {self.package} @ {self.host_version}"


def fetch_report(url: str, timeout: float = 30.0) -> bytes:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise ReportError(f"Cannot fetch the compatibility report from {url}: {exc}") from exc


def validate_report(data: bytes, *, now: dt.datetime, max_age_hours: float) -> tuple[dict, list[Entry]]:
    """Parse and validate the report; return it with typed entries or raise ReportError."""
    try:
        report = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportError(f"Compatibility report is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(report, dict):
        raise ReportError("Compatibility report must be a JSON object")
    if report.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        raise ReportError(f"Unsupported report schema_version {report.get('schema_version')!r}; this consumer only understands {SUPPORTED_SCHEMA_VERSION}")
    if report.get("full_run") is not True:
        raise ReportError("Compatibility report is not a full run (full_run is not true); a partial result must not be consumed as coverage")
    generated_at_raw = report.get("generated_at")
    if not isinstance(generated_at_raw, str):
        raise ReportError("Compatibility report has no generated_at timestamp")
    try:
        generated_at = dt.datetime.fromisoformat(generated_at_raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReportError(f"Cannot parse generated_at {generated_at_raw!r}: {exc}") from exc
    if generated_at.tzinfo is None:
        raise ReportError("generated_at must carry a timezone")
    age = now - generated_at
    if age > dt.timedelta(hours=max_age_hours):
        raise ReportError(f"Compatibility report is stale: generated_at {generated_at_raw} is {age.total_seconds() / 3600:.1f}h old (budget {max_age_hours}h); the registry publisher may have stopped")
    if not isinstance(report.get("run_id"), int):
        raise ReportError("Compatibility report has no integer run_id")
    results = report.get("results")
    if not isinstance(results, list):
        raise ReportError("Compatibility report has no results list")

    entries: list[Entry] = []
    for index, raw in enumerate(results):
        entry = _parse_entry(raw, index)
        if entry.status not in KNOWN_STATUSES:
            raise ReportError(f"Result {index} ({entry.package}) has unknown status {entry.status!r}; known statuses are {sorted(KNOWN_STATUSES)}")
        entries.append(entry)
    return report, entries


def _parse_entry(raw: object, index: int) -> Entry:
    if not isinstance(raw, dict):
        raise ReportError(f"Result {index} is not a JSON object")
    package = raw.get("package")
    host_version = raw.get("host_version")
    status = raw.get("status")
    required = raw.get("required")
    for field, value in (("package", package), ("host_version", host_version), ("status", status)):
        if not isinstance(value, str) or not value:
            raise ReportError(f"Result {index} has no {field}")
    if not isinstance(required, bool):
        raise ReportError(f"Result {index} ({package}) has no boolean required")
    # Older reports omit applicability. If supplied, it must agree with
    # whether integration was skipped due to API mismatch or passed.
    if status == "not_applicable" and "applicable" in raw and raw["applicable"] is not False:
        raise ReportError(f"Result {index} ({package}) has not_applicable status without applicable=false")
    if status == "passed" and "applicable" in raw and raw["applicable"] is not True:
        raise ReportError(f"Result {index} ({package}) has passed status without applicable=true")
    # The registry emits an explicit null when no CI job exists for the pair.
    ci_url = raw.get("ci_url", "")
    missing_job = status == "missing" and ci_url is None
    if not missing_job and (not isinstance(ci_url, str) or not ci_url):
        raise ReportError(f"Result {index} ({package}) has no ci_url")
    return Entry(
        package=package,
        version=str(raw.get("version", "unknown")),
        host_version=host_version,
        host_ref=str(raw.get("host_ref", "unknown")),
        required=required,
        status=status,
        ci_url=ci_url,
    )


def classify(entries: list[Entry]) -> tuple[list[Entry], list[Entry]]:
    """Split entries into confirmed regressions and infrastructure-only warnings."""
    regressions = [entry for entry in entries if entry.required and entry.status in ("failed", "not_applicable")]
    warnings = [entry for entry in entries if entry.status in ("setup_failed", "missing")]
    return regressions, warnings


def run_url(report: dict) -> str:
    return REGISTRY_RUN_URL.format(run_id=report["run_id"])


def _regression_details(entries: list[Entry]) -> list[str]:
    """Render every matching result in a stable order, including its evidence."""
    lines = [
        "| Package | Version | Host line | Host ref | Status | Explanation | Registry CI job |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in sorted(entries, key=lambda e: (e.host_ref, e.version, e.status, e.ci_url or "")):
        explanation = "Extension API requirement mismatch. Integration was not run." if entry.status == "not_applicable" else "Compatibility check failed against a declared host line."
        lines.append(f"| `{entry.package}` | `{entry.version}` | `{entry.host_version}` | `{entry.host_ref}` | `{entry.status}` | {explanation} | {entry.ci_url} |")
    return lines


def issue_body(entries: list[Entry], report: dict, label: str) -> str:
    return "\n".join(
        [
            "The registry compatibility report found confirmed regressions against a host line this released package declares support for.",
            "",
            *_regression_details(entries),
            "",
            f"Report run: {run_url(report)} (generated {report['generated_at']})",
            "",
            f"This issue is managed by the extension compat watch workflow; it closes automatically when the package recovers. Do not remove the `{label}` label or change the issue title — the workflow matches issues by both.",
        ]
    )


def update_comment(entries: list[Entry], report: dict) -> str:
    return "\n".join(
        [
            f"Current result(s) in the report generated {report['generated_at']}:",
            "",
            *_regression_details(entries),
            "",
            f"Report run: {run_url(report)}",
        ]
    )


def recovered_comment(entry: Entry | None, report: dict, title: str) -> str:
    if entry is not None:
        return "\n".join(
            [
                f"Recovered: status is `{entry.status}` in the report generated {report['generated_at']}.",
                f"Report run: {run_url(report)}",
                "Closing automatically.",
            ]
        )
    return "\n".join(
        [
            f"The report generated {report['generated_at']} no longer contains an entry for this package/host pair ({title}).",
            f"Report run: {run_url(report)}",
            "Closing automatically; reopen manually if this pair still matters.",
        ]
    )


class GitHub:
    """Minimal GitHub REST client for issue bookkeeping, standard library only."""

    def __init__(self, repo: str, token: str) -> None:
        self.repo = repo
        self.token = token

    def _request(self, method: str, path: str, payload: dict | None = None) -> object:
        url = f"https://api.github.com/repos/{self.repo}/{path}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise GitHubError(f"GitHub API {method} {path} failed: {exc.code} {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise GitHubError(f"GitHub API {method} {path} failed: {exc}") from exc
        return json.loads(body.decode("utf-8")) if body else None

    def ensure_label(self, name: str) -> None:
        # Creating is idempotent: an existing label answers 422, which is success here.
        try:
            self._request("POST", "labels", {"name": name, "color": "b60205", "description": "Released extension fails a declared host line (auto-managed)"})
        except GitHubError as exc:
            if "422" not in str(exc):
                raise

    def list_open_issues(self, label: str) -> list[dict]:
        issues: list[dict] = []
        page = 1
        while True:
            batch = self._request("GET", f"issues?state=open&labels={label}&per_page=100&page={page}")
            if not isinstance(batch, list):
                raise GitHubError(f"GitHub issue listing returned {type(batch).__name__}, expected a list")
            issues.extend(issue for issue in batch if isinstance(issue, dict) and "pull_request" not in issue)
            if len(batch) < 100:
                return issues
            page += 1

    def create_issue(self, title: str, body: str, label: str) -> int:
        result = self._request("POST", "issues", {"title": title, "body": body, "labels": [label]})
        if not isinstance(result, dict) or not isinstance(result.get("number"), int):
            raise GitHubError(f"GitHub issue creation for {title!r} returned no issue number")
        return result["number"]

    def last_comment(self, number: int) -> str | None:
        comments = self._request("GET", f"issues/{number}/comments?per_page=100")
        if not isinstance(comments, list) or not comments:
            return None
        last = comments[-1]
        return last.get("body") if isinstance(last, dict) else None

    def add_comment(self, number: int, body: str) -> None:
        self._request("POST", f"issues/{number}/comments", {"body": body})

    def close_issue(self, number: int, comment: str) -> None:
        self._request("PATCH", f"issues/{number}", {"state": "closed", "state_reason": "completed"})
        self._request("POST", f"issues/{number}/comments", {"body": comment})


def reconcile(
    github: GitHub,
    report: dict,
    regressions: list[Entry],
    entries: list[Entry],
    *,
    label: str,
    dry_run: bool,
) -> dict[str, list[str]]:
    """Open/update/close tracking issues to match the confirmed regressions."""
    # Match tracked issues by recomputed titles, never by parsing titles back.
    by_title: dict[str, list[Entry]] = {}
    for entry in regressions:
        by_title.setdefault(entry.title, []).append(entry)
    tracked = github.list_open_issues(label) if not dry_run else []
    tracked_by_title = {issue.get("title"): issue for issue in tracked if isinstance(issue.get("title"), str)}

    actions = {"opened": [], "updated": [], "closed": [], "unchanged": []}
    for title, grouped in by_title.items():
        existing = tracked_by_title.get(title)
        comment = update_comment(grouped, report)
        if existing is None:
            if dry_run:
                actions["opened"].append(title)
            else:
                github.create_issue(title, issue_body(grouped, report, label), label)
                actions["opened"].append(title)
        elif github.last_comment(existing["number"]) == comment:
            actions["unchanged"].append(title)
        else:
            if dry_run:
                actions["updated"].append(title)
            else:
                github.add_comment(existing["number"], comment)
                actions["updated"].append(title)

    # Stable and main can share a version. Every result for the title must pass.
    all_titles = {entry.title: entry for entry in entries}
    unresolved = {entry.title for entry in entries if entry.status != "passed"}
    for title, issue in tracked_by_title.items():
        if title in by_title:
            continue
        if title in unresolved:
            actions["unchanged"].append(title)
            continue
        if dry_run:
            actions["closed"].append(title)
            continue
        github.close_issue(issue["number"], recovered_comment(all_titles.get(title), report, title))
        actions["closed"].append(title)
    return actions


def write_summary(
    report: dict,
    regressions: list[Entry],
    warnings: list[Entry],
    actions: dict[str, list[str]],
    *,
    not_applicable: list[Entry] | None = None,
) -> str:
    lines = [
        f"## Extension compatibility report — {report['generated_at']}",
        "",
        f"Full run [{report['run_id']}]({run_url(report)}): **{len(regressions)} confirmed regression(s)**, {len(warnings)} infrastructure warning(s).",
        "",
    ]
    if regressions:
        lines += ["| Package | Version | Host line | Status |", "| --- | --- | --- | --- |"]
        lines += [f"| `{entry.package}` | `{entry.version}` | `{entry.host_version}` | `{entry.status}` |" for entry in regressions]
        lines.append("")
    if warnings:
        lines += [
            "### Registry infrastructure warnings (no issues opened)",
            "",
            "These statuses mean the registry could not test the pair, not that it is incompatible:",
            "",
            "| Package | Host line | Status |",
            "| --- | --- | --- |",
        ]
        lines += [f"| `{entry.package}` | `{entry.host_version}` | `{entry.status}` |" for entry in warnings]
        lines.append("")
    if not_applicable:
        lines += [
            "### Optional host API mismatches (no issues opened)",
            "",
            "The published extension's API requirement excludes these optional hosts; integration was not run.",
            "",
            "| Package | Host line | Status |",
            "| --- | --- | --- |",
        ]
        lines += [f"| `{entry.package}` | `{entry.host_version}` | `{entry.status}` |" for entry in not_applicable]
        lines.append("")
    lines += [
        "### Issues",
        "",
        f"- Opened: {len(actions['opened']) or 'none'}",
        f"- Updated: {len(actions['updated']) or 'none'}",
        f"- Closed (recovered or left the report): {len(actions['closed']) or 'none'}",
        f"- Unchanged: {len(actions['unchanged']) or 'none'}",
    ]
    summary = "\n".join(lines)
    print(summary)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(summary + "\n")
    return summary


def main() -> int:
    # Status glyphs and report data must survive hosts whose stdio encoding
    # cannot represent them (Windows code pages, POSIX C locale).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--report-url",
        default=os.environ.get("REPORT_URL") or DEFAULT_REPORT_URL,
        help="Compatibility report URL (default: the registry publication)",
    )
    parser.add_argument(
        "--max-age-hours",
        type=float,
        default=DEFAULT_MAX_AGE_HOURS,
        help=f"Freshness budget in hours (default: {DEFAULT_MAX_AGE_HOURS})",
    )
    parser.add_argument(
        "--label",
        default=DEFAULT_LABEL,
        help=f"Tracking issue label (default: {DEFAULT_LABEL})",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print the planned issue actions without writing to GitHub")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not args.dry_run and (not token or not repo):
        print("GITHUB_TOKEN and GITHUB_REPOSITORY are required unless --dry-run is set", file=sys.stderr)
        return 1

    try:
        report, entries = validate_report(fetch_report(args.report_url), now=dt.datetime.now(dt.UTC), max_age_hours=args.max_age_hours)
    except ReportError as exc:
        # Red means the report cannot be trusted — never treat stale or partial
        # data as coverage, and never open issues from it.
        print(f"Compatibility report validation failed: {exc}", file=sys.stderr)
        return 1

    regressions, warnings = classify(entries)
    github = GitHub(repo, token)
    try:
        if not args.dry_run:
            github.ensure_label(args.label)
        actions = reconcile(github, report, regressions, entries, label=args.label, dry_run=args.dry_run)
    except GitHubError as exc:
        # A trusted report whose issue channel failed must be red too, or
        # regressions would silently stop reaching maintainers.
        print(f"Managing regression issues failed: {exc}", file=sys.stderr)
        return 1
    optional_mismatches = [entry for entry in entries if entry.status == "not_applicable" and not entry.required]
    write_summary(report, regressions, warnings, actions, not_applicable=optional_mismatches)

    for entry in warnings:
        print(
            f"WARNING: {entry.package} @ {entry.host_version} is {entry.status} (registry infrastructure; no issue opened)",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
