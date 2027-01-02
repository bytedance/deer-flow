"""Offline checks of the triage workflow's label declarations and area rules."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("label_declarations", REPO_ROOT / "scripts/check_label_declarations.py")
assert SPEC is not None and SPEC.loader is not None
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


APPLIED = {
    "area:frontend",
    "area:backend",
    "area:agents",
    "area:sandbox",
    "area:skills",
    "area:mcp",
    "area:ci",
    "area:docs",
    "area:deps",
    "size/XS",
    "size/S",
    "size/M",
    "size/L",
    "size/XL",
    "risk:low",
    "risk:medium",
    "risk:high",
    "needs-validation",
    "first-time-contributor",
    "reviewing",
    "needs-triage",
}


def workflow(script: str) -> str:
    return "jobs:\n  triage:\n    steps:\n      - uses: actions/github-script@v8\n        with:\n          script: |\n" + "\n".join("            " + line for line in script.splitlines()) + "\n"


@pytest.fixture
def files(tmp_path, monkeypatch):
    labels = tmp_path / "labels.yml"
    triage = tmp_path / "triage.yml"
    labels.write_text("labels:\n" + "".join(f'  - name: "label-{i}"\n' for i in range(20)), encoding="utf-8")
    triage.write_text(workflow("github.rest.issues.addLabels({labels: ['label-0']});"), encoding="utf-8")
    monkeypatch.setattr(checker, "LABELS_FILE", labels)
    monkeypatch.setattr(checker, "TRIAGE_WORKFLOW", triage)
    return labels, triage


def test_repository_labels_are_declared():
    assert checker.applied_labels(checker.TRIAGE_WORKFLOW) == APPLIED
    assert checker.main() == 0


def test_provisioning_approval_label_is_declared_but_not_auto_assigned():
    manifest = yaml.safe_load((REPO_ROOT / ".github" / "labels.yml").read_text(encoding="utf-8"))
    declared = {label["name"] for label in manifest["labels"]}
    approval = "extension:provision-approved"
    assert {"extension", approval} <= declared
    assert approval not in checker.applied_labels(checker.TRIAGE_WORKFLOW)
    for template in (REPO_ROOT / ".github" / "ISSUE_TEMPLATE").glob("*.yml"):
        labels = yaml.safe_load(template.read_text(encoding="utf-8")).get("labels") or []
        assert approval not in labels


def test_missing_declaration_is_named(files, capsys):
    labels, triage = files
    labels.write_text("labels:\n" + "".join(f'  - name: "label-{i}"\n' for i in range(1, 21)), encoding="utf-8")
    assert checker.main() == 1
    assert "  - label-0\n" in capsys.readouterr().err


@pytest.mark.parametrize("count", [0, 19])
def test_declaration_parse_floor(files, count):
    labels, _ = files
    labels.write_text("labels:\n" + "".join(f'  - name: "label-{i}"\n' for i in range(count)), encoding="utf-8")
    with pytest.raises(SystemExit, match=f"Only {count} labels parsed"):
        checker.main()


def test_empty_extraction_fails(files):
    _, triage = files
    triage.write_text(workflow("core.info('no label operations');"), encoding="utf-8")
    with pytest.raises(SystemExit, match="No label literals"):
        checker.main()


@pytest.mark.parametrize("label", ["area:infra", "area:i18n", "awaiting-review", "priority:P1", "urgent", "needs approval", "待审核"])
def test_all_literal_label_names_are_checked(files, capsys, label):
    _, triage = files
    triage.write_text(workflow(f"github.rest.issues.addLabels({{labels: ['label-0', '{label}']}});"), encoding="utf-8")
    assert checker.main() == 1
    assert f"  - {label}\n" in capsys.readouterr().err


@pytest.mark.parametrize("comment", ["// someday maybe add 'needs-changes' here", "/* someday maybe add 'needs-changes' here */", "// addLabels({labels: ['needs-changes']});"])
def test_javascript_comments_are_not_labels(files, comment):
    _, triage = files
    triage.write_text(workflow(f"github.rest.issues.addLabels({{labels: ['label-0']}}); {comment}"), encoding="utf-8")
    assert checker.main() == 0


def test_regex_tokens_require_complete_character_classes():
    literal = r"/[a-z][/][\]]\[/gi"
    token = checker.JS_TOKEN.match(literal + ".test(path)")
    assert token is not None and token.lastgroup == "regex"
    assert token.group() == literal
    assert checker.JS_TOKEN.fullmatch("/[abc/") is None


def test_yaml_comments_are_not_labels(files):
    _, triage = files
    triage.write_text("# someday maybe add 'needs-changes' here\n" + workflow("addLabels({labels: ['label-0']});"), encoding="utf-8")
    assert checker.main() == 0


def test_unrelated_strings_and_logs_are_not_labels(files):
    _, triage = files
    triage.write_text(workflow("const unrelated = 'needs-changes';\ncore.info('needs-changes');\ncore.info(`mentions 'needs-changes'`);\naddLabels({labels: ['label-0']});"), encoding="utf-8")
    assert checker.main() == 0


def test_tracks_arrays_aliases_ternaries_and_mutations(files, capsys):
    _, triage = files
    triage.write_text(
        workflow("""
const paths = ['docs/'];
const RULES = [['area:i18n', [/^frontend\\//]], ['area:infra', [/^docker\\//]]];
const areaLabels = RULES.filter(([, rules]) => rules.length).map(([label]) => label);
const sizeLabel = paths.includes('not-a-label') ? 'size/XS' : 'size/M';
const desired = new Set([...areaLabels, sizeLabel]);
if (paths.length) desired.add('awaiting-review');
const toAdd = [...desired].filter(n => n !== 'not-a-label');
toAdd.push('needs approval');
const alias = toAdd;
github.rest.issues.addLabels({labels: alias});
"""),
        encoding="utf-8",
    )
    assert checker.applied_labels(triage) == {"area:i18n", "area:infra", "size/XS", "size/M", "awaiting-review", "needs approval"}
    assert checker.main() == 1
    assert "not-a-label" not in capsys.readouterr().err


def test_jobs_do_not_share_variable_bindings(files):
    _, triage = files
    triage.write_text(workflow("const labels = ['label-0'];\naddLabels({labels});") + workflow("const labels = ['label-1'];\naddLabels({labels});").replace("jobs:\n", "", 1).replace("  triage:\n", "  second:\n", 1), encoding="utf-8")
    assert checker.applied_labels(triage) == {"label-0", "label-1"}


def test_escaped_quotes_and_comment_markers_in_labels(files):
    _, triage = files
    triage.write_text(workflow(r"""addLabels({labels: ["owner's // note", 'needs \'review\'', 'area:\u0069' + '18n']});"""), encoding="utf-8")
    with pytest.raises((ValueError, SystemExit), match="computed|extract"):
        checker.applied_labels(triage)


def test_escaped_label_literals(files):
    _, triage = files
    triage.write_text(workflow(r"""addLabels({"labels": ["owner's // note", 'needs \'review\'', 'area:\u006918n']});"""), encoding="utf-8")
    assert checker.applied_labels(triage) == {"owner's // note", "needs 'review'", "area:i18n"}


@pytest.mark.parametrize("script", ["addLabels({labels: computed()});", "addLabels({labels: [`label-${number}`]});"])
def test_unresolved_or_computed_values_fail_closed(files, script):
    _, triage = files
    triage.write_text(workflow(script), encoding="utf-8")
    with pytest.raises(SystemExit, match="extract|computed"):
        checker.main()


@pytest.mark.parametrize("missing", [0, 1])
def test_missing_inputs_fail(files, missing):
    files[missing].unlink()
    with pytest.raises(SystemExit, match="Missing"):
        checker.main()


@pytest.mark.parametrize(
    "script",
    [
        "const labels = ['label-0', ...unknownLabels]; addLabels({labels});",
        "const labels = ['label-0', otherLabel]; addLabels({labels});",
        "const labels = ['label-0']; const alias = labels.map(n => transform(n)); addLabels({labels: alias});",
    ],
)
def test_partial_extraction_cannot_hide_unresolved_labels(files, script):
    _, triage = files
    triage.write_text(workflow(script), encoding="utf-8")
    with pytest.raises(SystemExit, match="extract|computed"):
        checker.main()


def test_nested_conditional_labels(files):
    _, triage = files
    triage.write_text(workflow("const label = first ? second ? 'label-0' : 'label-1' : 'label-2'; addLabels({labels: [label]});"), encoding="utf-8")
    assert checker.applied_labels(triage) == {"label-0", "label-1", "label-2"}


@pytest.mark.parametrize("label", sorted(APPLIED))
def test_every_real_applied_label_is_enforced(files, capsys, label):
    labels, triage = files
    manifest = (REPO_ROOT / ".github/labels.yml").read_text(encoding="utf-8")
    labels.write_text("\n".join(line for line in manifest.splitlines() if line.strip() not in {f'- name: "{label}"', f"- name: {label}"}), encoding="utf-8")
    triage.write_text((REPO_ROOT / ".github/workflows/triage.yml").read_text(encoding="utf-8"), encoding="utf-8")
    assert checker.main() == 1
    assert f"  - {label}\n" in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("node") is None, reason="Workflow replay requires Node.js")
def test_pr_area_labels_cover_backend_packages():
    harness = "backend/packages/harness"
    deerflow = REPO_ROOT / harness / "deerflow"
    specific_areas = {
        "agents": "area:agents",
        "subagents": "area:agents",
        "reflection": "area:agents",
        "sandbox": "area:sandbox",
        "skills": "area:skills",
        "mcp": "area:mcp",
    }
    cases = [
        ([f"{harness}/pyproject.toml", "backend/uv.lock"], {"area:backend", "area:deps"}),
        (["backend/packages/extension-api/deerflow_extension_api/__init__.py"], {"area:backend"}),
        ([f"{harness}/deerflow/__init__.py"], {"area:backend"}),
        ([f"{harness}/deerflow/agents_extra/example.py"], {"area:backend"}),
        (
            ["frontend/src/example.tsx", f"{harness}/deerflow/agents/example.py", f"{harness}/deerflow/community/README.md"],
            {"area:frontend", "area:agents", "area:backend", "area:docs"},
        ),
    ]
    for directory in sorted(deerflow.iterdir()):
        if directory.is_dir() and directory.name != "__pycache__":
            path = directory.relative_to(REPO_ROOT).as_posix()
            area = specific_areas.get(directory.name, "area:backend")
            cases.append(([f"{path}/example.py"], {area}))

    for (paths, expected), labels in zip(cases, replay_area_labels([paths for paths, _ in cases]), strict=True):
        assert sorted(labels) == sorted(expected), paths


@pytest.mark.skipif(shutil.which("node") is None, reason="Workflow replay requires Node.js")
def test_pr_area_labels_cover_the_helm_chart():
    """A chart-only change is release/deploy tooling, so it must carry an area.

    ``deploy/`` holds the Helm chart and nothing else: ``scripts/bump_version.sh``
    rewrites its versions, and ``scripts/verify_versions.sh`` plus the chart
    workflow gate its rendering. A PR that touches the chart and its
    ``backend/tests/test_helm_*.py`` proves nothing about the product areas, so
    before this rule it matched no entry at all and arrived with no area label
    (for example #8123, which reached merge with only its size and risk labels).
    """
    cases = [
        (
            ["deploy/helm/deer-flow/templates/nginx-deployment.yaml", "backend/tests/test_helm_image_pull_secrets.py"],
            {"area:ci"},
        ),
        (["deploy/helm/deer-flow/Chart.yaml"], {"area:ci"}),
        (["deploy/helm/deer-flow/README.md", "deploy/helm/deer-flow/values.yaml"], {"area:ci", "area:docs"}),
    ]

    for (paths, expected), labels in zip(cases, replay_area_labels([paths for paths, _ in cases]), strict=True):
        assert sorted(labels) == sorted(expected), paths


def test_stale_scan_can_replace_its_continuation_cache():
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/stale.yml").read_text(encoding="utf-8"))
    assert workflow["jobs"]["stale"]["permissions"]["actions"] == "write"


@pytest.mark.skipif(shutil.which("node") is None, reason="Workflow replay requires Node.js")
def test_active_linked_pr_protects_issue_from_stale_cleanup():
    workflow = yaml.load(
        (REPO_ROOT / ".github/workflows/stale.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    job = workflow["jobs"]["protect-linked-issues"]
    assert workflow["jobs"]["stale"]["needs"] == "protect-linked-issues"
    assert "active-pr" in workflow["jobs"]["stale"]["steps"][0]["with"]["exempt-issue-labels"]
    result = subprocess.run(
        [
            "node",
            "-e",
            """
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const script = JSON.parse(readFileSync(0, 'utf8'));
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const reconcile = new AsyncFunction('github', 'context', 'core', 'process', script);
const recent = new Date(Date.now() - 86400000).toISOString();
const old = new Date(Date.now() - 90 * 86400000).toISOString();
const issue = (number, labels, prs) => ({
  number,
  labels: { nodes: labels.map(name => ({ name })), pageInfo: { hasNextPage: false } },
  closedByPullRequestsReferences: {
    nodes: prs.map(([number, updatedAt]) => ({ number, state: 'OPEN', updatedAt })),
    pageInfo: { hasNextPage: false },
  },
});
const pages = [
  { nodes: [issue(7834, ['stale'], [[7835, recent]]), issue(7829, ['active-pr'], [[7830, old]])],
    pageInfo: { hasNextPage: true, endCursor: 'next' } },
  { nodes: [issue(42, ['active-pr', 'stale'], [[43, recent]]), issue(99, ['keep-open'], [])],
    pageInfo: { hasNextPage: false, endCursor: null } },
];

async function run(dryRun) {
  const calls = [];
  const github = {
    graphql: async (_query, args) => {
      calls.push(['query', args.cursor]);
      return { repository: { issues: args.cursor ? pages[1] : pages[0] } };
    },
    rest: { issues: {
      addLabels: async ({ issue_number, labels }) => calls.push(['add', issue_number, labels]),
      removeLabel: async ({ issue_number, name }) => calls.push(['remove', issue_number, name]),
    } },
  };
  await reconcile(github, { repo: { owner: 'bytedance', repo: 'deer-flow' } },
    { info() {} }, { env: { DRY_RUN: String(dryRun) } });
  return calls;
}

(async () => {
  const actual = await run(false);
  assert.deepEqual(actual, [
    ['query', null], ['add', 7834, ['active-pr']], ['remove', 7834, 'stale'],
    ['remove', 7829, 'active-pr'], ['query', 'next'], ['remove', 42, 'stale'],
  ]);
  assert.deepEqual(await run(true), [['query', null], ['query', 'next']]);
})().catch(error => { console.error(error); process.exitCode = 1; });
""",
        ],
        input=json.dumps(job["steps"][0]["with"]["script"]),
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Workflow replay requires Node.js")
def test_pr_synchronize_clears_the_stale_label():
    workflow = yaml.load(checker.TRIAGE_WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert "synchronize" in workflow["on"]["pull_request_target"]["types"]
    job = workflow["jobs"]["clear-stale"]
    assert job["permissions"] == {"pull-requests": "write"}
    result = subprocess.run(
        [
            "node",
            "-e",
            """
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { condition, script } = JSON.parse(readFileSync(0, 'utf8'));
const shouldRun = new Function('github', 'return ' + condition);
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const clearStale = new AsyncFunction('github', 'context', script);

for (const [event_name, action, expected] of [
  ['pull_request_target', 'synchronize', true],
  ['pull_request_target', 'opened', false],
  ['pull_request_review', 'submitted', false],
  ['schedule', undefined, false],
]) {
  assert.equal(shouldRun({ event_name, event: { action } }), expected);
}

async function replay(status) {
  const context = { repo: { owner: 'base-owner', repo: 'base-repo' }, payload: { pull_request: { number: 42 } } };
  const calls = [];
  const github = { rest: { issues: { removeLabel(request) {
    calls.push(request);
    if (status !== 200) throw Object.assign(new Error('label API error'), { status });
  } } } };
  const run = () => clearStale(github, context);
  if (status === 403) await assert.rejects(run, { status });
  else await run();
  assert.deepEqual(calls, [{ owner: 'base-owner', repo: 'base-repo', issue_number: 42, name: 'stale' }]);
}

Promise.all([200, 404, 403].map(replay));
""",
        ],
        input=json.dumps({"condition": job["if"], "script": job["steps"][0]["with"]["script"]}),
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


def replay_area_labels(changes: list[list[str | dict]], *, routing: bool = False) -> list[list[str]]:
    """Run the workflow's own ``AREA_RULES`` over each path list, using Node.

    The area labels are produced by JavaScript inside the workflow, so a Python
    copy of the rules would only prove itself. The workflow body is evaluated
    with a stub client that records the ``addLabels`` batches instead.
    """
    scripts = checker.workflow_scripts(checker.TRIAGE_WORKFLOW.read_text(encoding="utf-8"))
    (script,) = (source for source in scripts if "const AREA_RULES =" in source)
    result = subprocess.run(
        [
            "node",
            "-e",
            """
const { readFileSync } = require('node:fs');
const { script, changes, routing } = JSON.parse(readFileSync(0, 'utf8'));
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const applyLabels = new AsyncFunction('github', 'context', 'core', script);

async function replay(paths) {
  const labels = [];
  let routingAreas;
  const github = {
    paginate: (list) => list(),
    rest: {
      pulls: { listFiles: () => paths.map(file => typeof file === "string" ? { filename: file } : file) },
      issues: {
        listLabelsOnIssue: () => [],
        addLabels: (request) => { labels.push(...request.labels); },
      },
    },
  };
  const context = { repo: { owner: 'test', repo: 'test' }, payload: { pull_request: { number: 1 }, action: 'synchronize' } };
  await applyLabels(github, context, { info() {}, setOutput(name, value) {
    if (name === "routing_context") routingAreas = JSON.parse(value).areas;
  } });
  return routing ? routingAreas : labels.filter(label => label.startsWith('area:'));
}

Promise.all(changes.map(replay)).then(labels => console.log(JSON.stringify(labels)));
""",
        ],
        input=json.dumps({"script": script, "changes": changes, "routing": routing}),
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_review_routing_is_advisory_and_uses_only_trusted_base():
    jobs = yaml.safe_load(checker.TRIAGE_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    routing = jobs["review-routing-dry-run"]
    assert routing["needs"] == "pr-labels"
    assert routing["continue-on-error"] is True
    assert routing["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "issues": "read",
    }
    checkout = routing["steps"][0]
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    assert jobs["pr-labels"]["outputs"]["routing_context"] == "${{ steps.labels.outputs.routing_context }}"


@pytest.mark.skipif(shutil.which("node") is None, reason="Workflow replay requires Node.js")
def test_review_routing_includes_old_rename_path_without_changing_labels():
    changes = [[{"filename": "docs/new.md", "previous_filename": "backend/packages/harness/deerflow/sandbox/old.py"}]]
    assert replay_area_labels(changes) == [["area:docs"]]
    assert set(replay_area_labels(changes, routing=True)[0]) == {"area:docs", "area:sandbox"}
