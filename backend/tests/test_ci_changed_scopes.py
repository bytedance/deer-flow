"""Path-scoped CI: the scope rules, the real script on a PR merge commit, and the workflow wiring."""

from __future__ import annotations

import ast
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci_changed_scopes.py"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
FRONTEND_ROOT = REPO_ROOT / "frontend"

_spec = importlib.util.spec_from_file_location("ci_changed_scopes", SCRIPT)
scopes_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scopes_module)

# workflow file -> {job: scope it is gated on}
GATED_JOBS = {
    "backend-unit-tests.yml": {"default-install-collection": "backend", "backend-unit-tests": "backend"},
    "frontend-unit-tests.yml": {"frontend-unit-tests": "frontend"},
    "lint-check.yml": {"lint-backend": "backend", "lint-frontend": "frontend"},
}
ALWAYS_RUN_JOBS = {"lint-check.yml": {"agent-guidance", "frontend-scope-reads", "label-declarations"}}


def _workflow(name: str) -> dict:
    # BaseLoader keeps GitHub Actions' `on` key instead of YAML 1.1 bool True.
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


# --- scope rules -----------------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (["backend/app/gateway/app.py"], {"backend": True, "frontend": False}),
        (["backend/uv.lock", "docker/nginx/nginx.conf", "Makefile"], {"backend": True, "frontend": False}),
        (["frontend/src/app/page.tsx", "frontend/tests/unit/app/page.test.ts"], {"backend": False, "frontend": True}),
        # Frontend files that backend tests read keep the backend scope.
        (["frontend/package.json"], {"backend": True, "frontend": True}),
        (["frontend/src/content/en/harness/memory.mdx"], {"backend": True, "frontend": True}),
        (["frontend/src/core/memory/AGENTS.md"], {"backend": True, "frontend": True}),
        (["frontend/src/app/page.tsx", "backend/app/gateway/app.py"], {"backend": True, "frontend": True}),
        (["contracts/thread_goal_contract.json"], {"backend": True, "frontend": True}),
        (["examples/deerflow-extension-bookmarks/manifest.json"], {"backend": True, "frontend": True}),
        (["skills/public/data-analysis/SKILL.md"], {"backend": True, "frontend": True}),
        # frontend/Makefile runs `make test` through this launcher; backend tests also read it.
        (["scripts/pnpm.py"], {"backend": True, "frontend": True}),
        # A frontend test reads the backend's built-in capability catalog.
        (["backend/packages/harness/deerflow/capabilities/builtin.json"], {"backend": True, "frontend": True}),
        # A frontend test checks parity with the backend's extension documentation contract.
        (["backend/packages/harness/deerflow/extensions/documentation.py"], {"backend": True, "frontend": True}),
        # A new top-level directory is unknown to both lists: backend runs (skip-list), frontend does not.
        (["brand-new-dir/tool.py"], {"backend": True, "frontend": False}),
        (["scripts/ci_changed_scopes.py"], {"backend": True, "frontend": True}),
        ([".github/workflows/e2e-tests.yml"], {"backend": True, "frontend": True}),
        ([], {"backend": True, "frontend": True}),
    ],
)
def test_scopes_follow_what_each_suite_reads(changed: list[str], expected: dict[str, bool]) -> None:
    assert scopes_module.scopes_for(changed) == expected


# Frontend files the backend suite opened when all six CI shards ran under
# `strace -f -e trace=%file` (Linux, Python 3.12, PostgreSQL and Redis up).
TRACED_BACKEND_READS_UNDER_FRONTEND = (
    "frontend/AGENTS.md",
    "frontend/Makefile",
    "frontend/next.config.js",
    "frontend/package.json",
    "frontend/pnpm-lock.yaml",
    "frontend/src/AGENTS.md",
    "frontend/src/components/workspace/AGENTS.md",
    "frontend/src/components/workspace/browser-view/AGENTS.md",
    "frontend/src/content/en/application/configuration.mdx",
    "frontend/src/content/en/harness/configuration.mdx",
    "frontend/src/content/en/harness/customization.mdx",
    "frontend/src/content/en/harness/memory.mdx",
    "frontend/src/content/en/harness/middlewares.mdx",
    "frontend/src/content/en/harness/tools.mdx",
    "frontend/src/content/en/tutorials/create-your-first-harness.mdx",
    "frontend/src/content/en/tutorials/use-tools-and-skills.mdx",
    "frontend/src/content/zh/application/configuration.mdx",
    "frontend/src/content/zh/harness/configuration.mdx",
    "frontend/src/content/zh/harness/customization.mdx",
    "frontend/src/content/zh/harness/memory.mdx",
    "frontend/src/content/zh/harness/middlewares.mdx",
    "frontend/src/content/zh/harness/tools.mdx",
    "frontend/src/content/zh/tutorials/create-your-first-harness.mdx",
    "frontend/src/content/zh/tutorials/use-tools-and-skills.mdx",
    "frontend/src/core/api/api-client.ts",
    "frontend/src/core/auth/AGENTS.md",
    "frontend/src/core/background-tasks/AGENTS.md",
    "frontend/src/core/extensions/bundled-documentation.json",
    "frontend/src/core/memory/AGENTS.md",
    "frontend/src/core/models/AGENTS.md",
    "frontend/tests/e2e/AGENTS.md",
)


@pytest.mark.parametrize("path", TRACED_BACKEND_READS_UNDER_FRONTEND)
def test_frontend_files_the_backend_suite_reads_keep_the_backend_scope(path: str) -> None:
    assert scopes_module.scopes_for([path])["backend"] is True
    if path.rsplit("/", 1)[-1] != "AGENTS.md":
        assert not scopes_module.docs_only_for([path])


def _frontend_path_chain(value: ast.expr, constants: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    suffix: list[ast.expr] = []
    while isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div):
        suffix.append(value.right)
        value = value.left
    segments = list(constants.get(value.id, ())) if isinstance(value, ast.Name) else []
    if not segments:
        suffix.append(value)
    for part in reversed(suffix):
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            segments.append(part.value)
        elif segments:
            segments.append("<any>")
            break
    return tuple(segments) if segments and segments[0] == "frontend" else ()


def _frontend_paths_named_in_python(source: Path) -> set[str]:
    """Find frontend path literals and pathlib chains, including module-level aliases."""
    named: set[str] = set()
    text = source.read_text(encoding="utf-8")
    # Every path this finds starts with the literal "frontend"; most files never spell it.
    if "frontend" not in text:
        return named
    tree = ast.parse(text)
    constants: dict[str, tuple[str, ...]] = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        path = _frontend_path_chain(value, constants)
        if path and path[-1] != "<any>":
            constants.update((target.id, path) for target in targets if isinstance(target, ast.Name))

    # Only the outermost `/` chain names the full path; its left operands are partial chains.
    inner = {id(node.left) for node in ast.walk(tree) if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("frontend/"):
            named.add(node.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and id(node) not in inner:
            path = _frontend_path_chain(node, constants)
            if path:
                named.add("/".join(path))
    return named


def test_backend_scope_scan_follows_frontend_path_constants(tmp_path: Path) -> None:
    source = tmp_path / "test_frontend_reads.py"
    source.write_text(
        """\
FRONTEND = ROOT / "frontend"
SOURCE_DIR: Path = FRONTEND / "src"
SOURCE_ALIAS = SOURCE_DIR
(FRONTEND / "src" / "env.js").read_text()
(SOURCE_ALIAS / filename).read_text()
""",
        encoding="utf-8",
    )
    assert {"frontend/src/env.js", "frontend/src/<any>"} <= _frontend_paths_named_in_python(source)


# Existing frontend paths backend code names as data, without opening them.
NAMED_BUT_NOT_READ = {
    # Matched against .dockerignore patterns; only .dockerignore is read.
    ("backend/tests/test_dockerignore_excludes_runtime_data.py", "frontend/src/env.js"),
    ("backend/tests/test_dockerignore_excludes_runtime_data.py", "frontend/tests/unit/core/extensions/bookmarks.test.ts"),
}


def test_backend_code_names_no_frontend_path_outside_the_backend_scope() -> None:
    # A static scan cannot tell a read from a mention, so it flags every existing
    # frontend path that backend code names and would not run the backend scope.
    own_files = {SCRIPT, Path(__file__).resolve()}
    sources = [*(REPO_ROOT / "backend").glob("tests/**/*.py"), *(REPO_ROOT / "scripts").glob("*.py"), *(REPO_ROOT / "backend" / "scripts").rglob("*.py")]
    named = {(source.relative_to(REPO_ROOT).as_posix(), path) for source in sources if source.resolve() not in own_files for path in _frontend_paths_named_in_python(source)}

    assert any(path.startswith("frontend/src/content/") for _, path in named), "the scanner no longer sees the documentation tests' path chains"
    skipped = set()
    for source, path in named:
        target = REPO_ROOT / path.split("/<any>", 1)[0]
        if not target.exists():
            continue
        probe = f"{path.split('/<any>', 1)[0].rstrip('/')}/any" if target.is_dir() else path
        if not scopes_module.scopes_for([probe])["backend"]:
            skipped.add((source, path))
    assert skipped - NAMED_BUT_NOT_READ == set(), "add the read paths to BACKEND_READS_UNDER_SKIPPED in scripts/ci_changed_scopes.py"
    assert NAMED_BUT_NOT_READ <= named, "drop entries from NAMED_BUT_NOT_READ that backend code no longer names"
    # Preserve the narrow website exception if a future backend test or
    # script starts naming a blog path. A dynamic child below that directory
    # also counts as a dependency; don't silently broaden the skip.
    blog_prefixes = (*scopes_module.BLOG_POST_PREFIXES, scopes_module.BLOG_IMAGE_PREFIX)
    blog_paths = {(source, path) for source, path in named if any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in blog_prefixes)}
    assert not blog_paths, "review docs-only eligibility before adding backend reads of blog content"


@pytest.mark.parametrize(
    ("locale", "directory", "should_reject"),
    [("en", "posts", True), ("zh", "posts", True), ("en", "posts_archive", False)],
)
def test_blog_dependency_guard_detects_directory_globs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str, directory: str, should_reject: bool) -> None:
    source = tmp_path / "backend/tests/test_blog_consumer.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        f'POSTS = ROOT / "frontend" / "src" / "content" / "{locale}" / "{directory}"\nfor post in POSTS.glob("*.mdx"):\n    post.read_text()\n',
        encoding="utf-8",
    )
    post = tmp_path / "frontend" / "src" / "content" / locale / directory / "article.mdx"
    post.parent.mkdir(parents=True)
    post.write_text("example", encoding="utf-8")
    monkeypatch.setitem(globals(), "REPO_ROOT", tmp_path)
    monkeypatch.setitem(globals(), "NAMED_BUT_NOT_READ", set())

    if should_reject:
        with pytest.raises(AssertionError, match="review docs-only eligibility"):
            test_backend_code_names_no_frontend_path_outside_the_backend_scope()
    else:
        test_backend_code_names_no_frontend_path_outside_the_backend_scope()


# --- docs-only eligibility is independent of the existing read scopes ---------


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (["frontend/src/content/en/posts/article.mdx", "frontend/src/content/zh/posts/article.mdx", "frontend/public/images/blog/shot.png"], True),
        (["README.md", "README_zh.md", "CONTRIBUTING.md", "CHANGELOG.md"], True),
        (["docs/guide/blog.md", "docs/plans/design.md", "docs/superpowers/specs/design.md"], True),
        (
            [
                "AGENTS.md",
                "backend/AGENTS.md",
                "backend/packages/harness/deerflow/runtime/AGENTS.md",
                "backend/packages/harness/deerflow/skills/AGENTS.md",
                "frontend/src/AGENTS.md",
                "scripts/AGENTS.md",
                "docker/AGENTS.md",
                "skills/AGENTS.md",
            ],
            True,
        ),
        (["frontend/src/content/en/posts/article.mdx", "backend/app/gateway/app.py"], False),
        (["frontend/src/content/en/posts/article.mdx", "frontend/src/content/en/harness/memory.mdx"], False),
        (["docs/guide/blog.md", "config.example.yaml"], False),
        (["backend/docs/RUN_EVENT_STREAM.md"], False),
        (["backend/docs/extension-model-invocation.md"], False),
        (["skills/public/data-analysis/SKILL.md"], False),
        (["skills/public/data-analysis/AGENTS.md"], False),
        (["backend/tests/fixtures/AGENTS.md"], False),
        (["backend/tests/fixtures/input.md"], False),
        (["examples/README.md"], False),
        (["docs/experiments/example/README.md"], False),
        (["docs/guide/CLAUDE.md"], False),
        (["docs/guide/unknown.py"], False),
        (["docs/guide/../contracts/file.md"], False),
        (["frontend/public/images/blog/unknown.js"], False),
        ([".github/workflows/backend-unit-tests.yml", "README.md"], False),
        ([], False),
    ],
)
def test_docs_only_paths_require_an_explicit_document_category(changed: list[str], expected: bool) -> None:
    assert scopes_module.docs_only_for(changed) is expected


# --- the real script on a PR-shaped checkout ---------------------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _run_script(checkout: Path, event: str) -> dict[str, str]:
    result = subprocess.run(
        [sys.executable, "scripts/ci_changed_scopes.py", "--event", event],
        cwd=checkout,
        check=True,
        capture_output=True,
        text=True,
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "scripts" / SCRIPT.name)
    for relative in ("backend/app.py", "frontend/src/page.tsx"):
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text("v1\n", encoding="utf-8", newline="\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return repo


def _open_pr_merge_commit(repo: Path, changes: dict[str, str], base_moves: dict[str, str]) -> None:
    """Shape HEAD like GitHub's refs/pull/N/merge: parent 1 is the base tip, parent 2 the PR head."""
    ident = ("-c", "user.name=t", "-c", "user.email=t@t")
    _git(repo, "checkout", "-q", "-b", "pr")
    for relative, text in changes.items():
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(text, encoding="utf-8", newline="\n")
    _git(repo, *ident, "add", ".")
    _git(repo, *ident, "commit", "-q", "-m", "pr")
    _git(repo, "checkout", "-q", "main")
    for relative, text in base_moves.items():
        (repo / relative).write_text(text, encoding="utf-8", newline="\n")
    _git(repo, *ident, "commit", "-q", "-am", "main moved on")
    _git(repo, *ident, "merge", "-q", "--no-ff", "-m", "merge pr", "pr")


def test_script_scopes_only_the_pr_changes_not_base_branch_progress(checkout: Path) -> None:
    # The base branch changed backend after the PR branched; only the PR's frontend change counts.
    _open_pr_merge_commit(checkout, {"frontend/src/page.tsx": "v2\n"}, base_moves={"backend/app.py": "v2\n"})

    assert _run_script(checkout, "pull_request") == {"backend": "false", "frontend": "true", "docs_only": "false", "guidance_only": "false"}


def test_script_marks_only_document_changes_in_the_pr(checkout: Path) -> None:
    _open_pr_merge_commit(checkout, {"docs/guide/blog.md": "new guide\n", "AGENTS.md": "instructions\n"}, base_moves={"backend/app.py": "v2\n"})

    assert _run_script(checkout, "pull_request") == {"backend": "true", "frontend": "false", "docs_only": "true", "guidance_only": "false"}
    assert _run_script(checkout, "push") == {"backend": "true", "frontend": "true", "docs_only": "false", "guidance_only": "false"}


def test_script_rejects_executable_document_mode(checkout: Path) -> None:
    path = "docs/guide/blog.md"
    _open_pr_merge_commit(checkout, {path: "new guide\n"}, base_moves={"backend/app.py": "v2\n"})
    _git(checkout, "update-index", "--chmod=+x", path)
    _git(checkout, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--amend", "--no-edit", "-q")

    assert _run_script(checkout, "pull_request")["docs_only"] == "false"


def test_script_does_not_treat_a_code_to_document_rename_as_docs_only(checkout: Path) -> None:
    # Both paths from a rename must count. The base source is executable code.
    ident = ("-c", "user.name=t", "-c", "user.email=t@t")
    _git(checkout, "checkout", "-q", "-b", "pr")
    (checkout / "docs/guide").mkdir(parents=True)
    _git(checkout, "mv", "backend/app.py", "docs/guide/moved.md")
    _git(checkout, *ident, "commit", "-q", "-m", "rename code")
    _git(checkout, "checkout", "-q", "main")
    _git(checkout, *ident, "merge", "-q", "--no-ff", "-m", "merge pr", "pr")

    assert _run_script(checkout, "pull_request")["docs_only"] == "false"


def test_script_runs_every_scope_on_push(checkout: Path) -> None:
    _open_pr_merge_commit(checkout, {"frontend/src/page.tsx": "v2\n"}, base_moves={"backend/app.py": "v2\n"})

    assert _run_script(checkout, "push") == {"backend": "true", "frontend": "true", "docs_only": "false", "guidance_only": "false"}


def test_script_fails_open_when_the_diff_is_unknown(checkout: Path) -> None:
    # A single root commit has no HEAD^1, as with a too-shallow checkout.
    assert _run_script(checkout, "pull_request") == {"backend": "true", "frontend": "true", "docs_only": "false", "guidance_only": "false"}


@pytest.mark.skipif(sys.platform == "win32", reason="the stub git is a POSIX shell script")
def test_script_fails_open_when_a_changed_path_is_not_utf8(checkout: Path, tmp_path: Path) -> None:
    # `git diff -z` prints raw path bytes; many filesystems refuse to create such a file, so stub git.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "git"
    stub.write_text("#!/bin/sh\nprintf 'frontend/src/\\377.tsx\\0'\n", encoding="utf-8")
    stub.chmod(0o755)
    result = subprocess.run(
        [sys.executable, "scripts/ci_changed_scopes.py", "--event", "pull_request"],
        cwd=checkout,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
    )

    assert dict(line.split("=", 1) for line in result.stdout.splitlines()) == {"backend": "true", "frontend": "true", "docs_only": "false", "guidance_only": "false"}
    assert "running every scope" in result.stderr


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"backend/packages/harness/deerflow/sandbox/AGENTS.md": "guide"}, "true"),
        ({"frontend/src/AGENTS.md": "guide", "AGENTS.md": "root"}, "true"),
        ({"backend/AGENTS.md": "guide", "README.md": "readme"}, "false"),
        ({"backend/AGENTS.md": "guide", "backend/app.py": "v3"}, "false"),
        ({"skills/public/example/AGENTS.md": "skill"}, "false"),
        ({"backend/tests/fixtures/AGENTS.md": "fixture"}, "false"),
        ({"backend/AGENTS.md": "guide", ".github/workflows/ci.yml": "workflow"}, "false"),
    ],
)
def test_guidance_only_uses_the_real_pr_merge_diff(checkout: Path, files: dict[str, str], expected: str) -> None:
    _open_pr_merge_commit(checkout, files, base_moves={"frontend/src/page.tsx": "base update"})
    assert _run_script(checkout, "pull_request").get("guidance_only") == expected
    assert _run_script(checkout, "push").get("guidance_only") == "false"
    assert _run_script(checkout, "workflow_dispatch").get("guidance_only") == "false"


def test_guidance_only_rejects_a_mode_change(checkout: Path) -> None:
    path = "backend/AGENTS.md"
    _open_pr_merge_commit(checkout, {path: "guide"}, base_moves={"frontend/src/page.tsx": "base update"})
    _git(checkout, "update-index", "--chmod=+x", path)
    _git(checkout, "-c", "user.name=t", "-c", "user.email=t", "commit", "--amend", "--no-edit", "-q")
    assert _run_script(checkout, "pull_request").get("guidance_only") == "false"


GUIDANCE_GATED_JOBS = {
    "backend-blocking-io-tests.yml": ("backend-blocking-io",),
    "bundled-extension-tests.yml": ("bundled-extension-tests",),
    "replay-e2e.yml": ("backend-replay-golden", "fullstack-replay-render"),
    "e2e-tests.yml": ("e2e-tests",),
    "frontend-unit-tests.yml": ("frontend-unit-tests",),
    "lint-check.yml": ("lint-backend", "lint-frontend"),
    "extension-package-check.yml": ("check-packages",),
    "backend-windows-live-policy.yml": ("windows-live-policy",),
    "sandbox-image-smoke.yml": ("sandbox-image-smoke",),
    "backend-benchmark-tests.yml": ("backend-benchmark-tests",),
}


@pytest.mark.parametrize("name", sorted(GUIDANCE_GATED_JOBS))
def test_guidance_only_skips_functional_jobs_without_removing_checks(name: str) -> None:
    jobs = _workflow(name)["jobs"]
    changes = jobs["changes"]
    assert changes["outputs"]["guidance_only"] == "${{ steps.scopes.outputs.guidance_only }}"
    assert changes["steps"][0]["with"]["fetch-depth"] == "2"
    assert any("ci_changed_scopes.py --event" in step.get("run", "") for step in changes["steps"])
    # New scope jobs must not add a runner or queue delay to push/scheduled/manual CI.
    new_scope_job = name not in {"frontend-unit-tests.yml", "lint-check.yml"}
    if new_scope_job:
        assert changes["if"] == "github.event_name == 'pull_request'"
    for job_name in GUIDANCE_GATED_JOBS[name]:
        assert jobs[job_name]["needs"] == "changes"
        assert "needs.changes.outputs.guidance_only != 'true'" in jobs[job_name]["if"]
        if new_scope_job:
            assert "!cancelled()" in jobs[job_name]["if"]
            # Failure or missing scope is not evidence that the PR is guidance-only.
            assert "github.event_name != 'pull_request' || needs.changes.result != 'success' || needs.changes.outputs.guidance_only != 'true'" in jobs[job_name]["if"]


def test_document_contracts_belong_to_the_existing_guidance_job() -> None:
    lint = _workflow("lint-check.yml")["jobs"]["agent-guidance"]
    steps = lint["steps"]
    assert not lint.get("if")
    assert any("--base-ref" in step.get("run", "") for step in steps)
    assert any("--before" in step.get("run", "") for step in steps)
    contracts = next(step for step in steps if step.get("name") == "Validate documentation contracts")
    assert "--noconftest" in contracts["run"]
    assert "tests/test_agent_guidance_check.py" in contracts["run"]
    assert "tests/test_client_live_policy.py::test_documentation_matches_live_test_commands" in contracts["run"]
    assert not any("uv sync" in step.get("run", "") for step in steps)


# --- workflow wiring --------------------------------------------------------


@pytest.mark.parametrize("name", sorted(GATED_JOBS))
def test_workflow_gates_heavy_jobs_on_the_shared_change_job(name: str) -> None:
    jobs = _workflow(name)["jobs"]
    changes = jobs["changes"]

    checkout_step = next(step for step in changes["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout_step["with"]["fetch-depth"] == "2"
    assert any("scripts/ci_changed_scopes.py --event" in step.get("run", "") and step.get("id") == "scopes" for step in changes["steps"])
    assert set(changes["outputs"]) == set(scopes_module.SCOPES) | ({"docs_only"} if name == "backend-unit-tests.yml" else {"guidance_only"})

    for job, scope in GATED_JOBS[name].items():
        assert jobs[job]["needs"] == "changes", f"{name}:{job} must wait for the change job"
        expected_if = f"needs.changes.outputs.{scope} == 'true'"
        if name == "backend-unit-tests.yml":
            expected_if += " && needs.changes.outputs.docs_only != 'true'"
        else:
            expected_if += " && needs.changes.outputs.guidance_only != 'true'"
        assert jobs[job]["if"] == expected_if
    for job in ALWAYS_RUN_JOBS.get(name, ()):
        assert "needs" not in jobs[job] and "if" not in jobs[job], f"{name}:{job} is cheap and must always run"


def test_docs_only_skips_collection_because_guidance_owns_document_contracts() -> None:
    jobs = _workflow("backend-unit-tests.yml")["jobs"]
    assert jobs["changes"]["outputs"]["docs_only"] == "${{ steps.scopes.outputs.docs_only }}"
    collection = jobs["default-install-collection"]
    assert collection["if"] == "needs.changes.outputs.backend == 'true' && needs.changes.outputs.docs_only != 'true'"
    assert not any(step.get("name") == "Validate documentation contracts" for step in collection["steps"])
    assert any(step.get("name") == "Collect backend tests" for step in collection["steps"])


@pytest.mark.parametrize("name", sorted(GATED_JOBS))
def test_workflow_cancels_superseded_runs(name: str) -> None:
    concurrency = _workflow(name)["concurrency"]

    assert "github.event.pull_request.number || github.ref" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "true"


def test_late_draft_approval_cannot_cancel_ready_checks() -> None:
    # Workflow concurrency applies before jobs evaluate their draft guards.
    for path in WORKFLOWS.glob("*.y*ml"):
        workflow = _workflow(path.name)
        if "concurrency" not in workflow:
            continue
        if any("github.event.pull_request.draft" in job.get("if", "") for job in workflow["jobs"].values()):
            group = workflow["concurrency"]["group"]
            assert group.endswith("${{ github.event.pull_request.draft && '-draft' || '' }}"), path.name


# --- frontend reads stay inside the frontend scope ---------------------------
# lint-check.yml runs this check on every PR; these tests pin the scanner.


def test_frontend_only_reads_paths_inside_its_scope() -> None:
    reads = scopes_module.frontend_reads_outside_frontend(REPO_ROOT)

    assert reads, "the scanner found no reads outside frontend/; it no longer recognizes the read patterns"
    assert reads.get("scripts/pnpm.py") == {"Makefile"}, "the scanner no longer reads frontend/Makefile"
    outside = {path: sorted(files) for path, files in reads.items() if not scopes_module.scopes_for([path])["frontend"]}
    assert outside == {}, "add these paths to FRONTEND_PREFIXES in scripts/ci_changed_scopes.py"


@pytest.mark.parametrize(
    "read",
    [
        pytest.param('readFileSync(path.resolve(__dirname, "../../../backend/pyproject.toml"));\n', id="dirname"),
        pytest.param('readFileSync(new URL(\n  "../../../backend/pyproject.toml",\n  import.meta.url,\n));\n', id="import-meta-url"),
    ],
)
def test_frontend_read_check_fails_on_a_new_read_outside_the_scope(tmp_path: Path, capsys: pytest.CaptureFixture[str], read: str) -> None:
    unit = tmp_path / "frontend" / "tests" / "unit"
    unit.mkdir(parents=True)
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "contracts").mkdir()
    (unit / "contract.test.ts").write_text('readFileSync(path.join(process.cwd(), "../contracts"));\n', encoding="utf-8")
    assert scopes_module.check_frontend_reads(tmp_path) == 0

    (unit / "version.test.ts").write_text(read, encoding="utf-8")
    assert scopes_module.check_frontend_reads(tmp_path) == 1
    assert "tests/unit/version.test.ts reads backend/pyproject.toml" in capsys.readouterr().err
