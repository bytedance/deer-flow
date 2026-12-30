"""Website deployment: the veFaaS package, the release and rollback flow, and the workflow's secret boundary."""

from __future__ import annotations

import http.client
import importlib.util
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import urllib.error
import zipfile
from pathlib import Path

import pytest
import yaml
from support.shell import require_script_bash
from support.symlinks import symlink_or_skip

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "deploy_website.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "website-deploy.yml"
CODEOWNERS = REPO_ROOT / ".github" / "CODEOWNERS"
WEBSITE_MAINTAINERS = {"@YukoOshima", "@WillemJiang", "@kevinisbest"}


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    # dataclasses look their module up in sys.modules while the class is created.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


deploy = _load("deploy_website", SCRIPT)
scopes = _load("ci_changed_scopes_for_deploy", REPO_ROOT / "scripts" / "ci_changed_scopes.py")

THREAD = "7cfa5f8f-a2f8-47ad-acbd-da7137baf990"
BUILD_ID = "build-123"


# --- package -------------------------------------------------------------------


def _standalone(root: Path, *, with_links: bool = False) -> Path:
    build = root / "standalone-build"
    files = {
        "server.js": "require('next')",
        ".next/BUILD_ID": BUILD_ID,
        ".next/static/chunks/app.js": "console.log(1)",
        f"public/demo/threads/{THREAD}/thread.json": "{}",
        "node_modules/.pnpm/real/index.js": "module.exports = 1",
        ".DS_Store": "finder",
    }
    for relative, text in files.items():
        (build / relative).parent.mkdir(parents=True, exist_ok=True)
        (build / relative).write_text(text, encoding="utf-8")
    # Links are only needed by the link-preservation assertion; keep them
    # opt-in so the missing-asset, release and rollback cases still run on
    # hosts that cannot create symlinks (stock Windows without Developer Mode).
    if with_links:
        symlink_or_skip(build / "node_modules" / "linked-file.js", Path(".pnpm") / "real" / "index.js")
        symlink_or_skip(build / "node_modules" / "linked-dir", Path(".pnpm") / "real", target_is_directory=True)
    return build


def test_package_puts_the_build_under_standalone_and_keeps_links(tmp_path: Path) -> None:
    output = tmp_path / "site.zip"

    deploy.package(_standalone(tmp_path, with_links=True), output)

    with zipfile.ZipFile(output) as archive:
        entries = {info.filename: info for info in archive.infolist()}
        assert all(name.startswith("standalone/") for name in entries)
        assert {"standalone/server.js", "standalone/.next/BUILD_ID", f"standalone/public/demo/threads/{THREAD}/thread.json"} <= set(entries)
        assert "standalone/.DS_Store" not in entries
        for link, target in (("standalone/node_modules/linked-file.js", ".pnpm/real/index.js"), ("standalone/node_modules/linked-dir", ".pnpm/real")):
            assert stat.S_ISLNK(entries[link].external_attr >> 16)
            assert archive.read(link).decode() == target
        assert not any(name.startswith("standalone/node_modules/linked-dir/") for name in entries), "a linked directory is stored once, as a link"
    assert deploy.read_package(output) == deploy.PackageFacts(build_id=BUILD_ID, demo_thread=THREAD)


@pytest.mark.parametrize(
    ("target", "message"),
    [
        pytest.param(Path("..") / ".." / "outside.js", "links outside the build", id="outside the build"),
        pytest.param(Path(".pnpm") / "missing.js", "is not in the build", id="dangling inside the build"),
    ],
)
def test_package_rejects_a_link_that_would_dangle_on_vefaas(tmp_path: Path, target: Path, message: str) -> None:
    build = _standalone(tmp_path)
    (tmp_path / "outside.js").write_text("x", encoding="utf-8")
    symlink_or_skip(build / "node_modules" / "broken.js", target)

    with pytest.raises(deploy.DeployError, match=message):
        deploy.package(build, tmp_path / "site.zip")


@pytest.mark.parametrize("missing", [".next/static", "public", ".next/BUILD_ID"])
def test_package_rejects_a_build_without_the_copied_assets(tmp_path: Path, missing: str) -> None:
    build = _standalone(tmp_path)
    target = build / missing
    shutil.rmtree(target) if target.is_dir() else target.unlink()

    with pytest.raises(deploy.DeployError):
        deploy.package(build, tmp_path / "site.zip")


# --- release and rollback ------------------------------------------------------------


class FakeClient:
    """Records veFaaS calls; each GetReleaseStatus pops the next scripted status."""

    def __init__(self, statuses: list[dict], failing_release: int | None = None) -> None:
        self.statuses = statuses
        self.failing_release = failing_release
        self.calls: list[tuple[str, dict, str]] = []
        self.uploads: list[tuple[str, int]] = []

    def call(self, action: str, body: dict, version: str = deploy.API_VERSION) -> dict:
        self.calls.append((action, body, version))
        if action == "GetReleaseStatus":
            return self.statuses.pop(0)
        if action == "GetCodeUploadAddress":
            return {"UploadAddress": "https://upload.example/presigned"}
        if action == "Release":
            if body["RevisionNumber"] == self.failing_release:
                raise deploy.DeployError("Release failed: InternalError: busy")
            return {"NewRevisionNumber": body["RevisionNumber"] or 8}
        return {}

    def upload(self, url: str, data: bytes) -> None:
        self.uploads.append((url, len(data)))

    def releases(self) -> list[int]:
        return [body["RevisionNumber"] for action, body, _ in self.calls if action == "Release"]


class Response(io.BytesIO):
    def __init__(self, status: int, body: bytes) -> None:
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _site(serving_build: str = BUILD_ID, broken: BaseException | None = None):
    """A fake site whose home page links one script and which serves one build's manifest."""

    def urlopen(request, timeout=None):
        path = request.full_url.split("://", 1)[1].split("/", 1)[1]
        path = "/" + path
        if broken is not None and path == "/en/docs":
            raise broken
        pages = {
            "/": b'<html><script src="/_next/static/chunks/app.js"></script></html>',
            "/_next/static/chunks/app.js": b"js",
            f"/_next/static/{serving_build}/_buildManifest.js": b"manifest",
            "/en/docs": b"docs",
            f"/showcase/{THREAD}": b"showcase",
            f"/demo/threads/{THREAD}/thread.json": b"{}",
        }
        if path not in pages:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
        return Response(200, pages[path])

    return urlopen


def _settings(tmp_path: Path) -> object:
    output = tmp_path / "site.zip"
    deploy.package(_standalone(tmp_path), output)
    return deploy.ReleaseSettings(function_id="fn", package=output, site_url="https://site.example", description="test", smoke_attempts=2, smoke_interval=0, poll_interval=0)


STABLE_7 = {"Status": "done", "StableRevisionNumber": 7}
DONE_8 = {"Status": "done", "StableRevisionNumber": 8, "NewRevisionNumber": 8}


def test_release_uploads_publishes_and_checks_the_new_build(tmp_path: Path) -> None:
    client = FakeClient([STABLE_7, {"Status": "inprogress"}, DONE_8])

    revision = deploy.release(client, _settings(tmp_path), log=lambda _: None, urlopen=_site(), sleep=lambda _: None)

    assert revision == 8
    assert [action for action, _, _ in client.calls] == ["GetReleaseStatus", "GetCodeUploadAddress", "CodeUploadCallback", "Release", "GetReleaseStatus", "GetReleaseStatus"]
    assert ("CodeUploadCallback", {"FunctionId": "fn"}, deploy.CALLBACK_API_VERSION) in client.calls
    assert client.uploads and client.uploads[0][1] == (tmp_path / "site.zip").stat().st_size
    assert client.releases() == [0], "only the new code is published; nothing is rolled back"


def test_release_leaves_a_failed_rollout_to_vefaas(tmp_path: Path) -> None:
    client = FakeClient([STABLE_7, {"Status": "failed", "StatusMessage": "pod ready timeout", "StableRevisionNumber": 7}])

    with pytest.raises(deploy.DeployError, match="keeps revision 7 serving"):
        deploy.release(client, _settings(tmp_path), log=lambda _: None, urlopen=_site(), sleep=lambda _: None)
    assert client.releases() == [0]


@pytest.mark.parametrize(
    "site",
    [
        pytest.param(_site(serving_build="old-build"), id="the old revision still serves"),
        pytest.param(_site(broken=http.client.IncompleteRead(b"partial", 10)), id="a read breaks mid-response"),
    ],
)
def test_release_restores_the_previous_revision_when_the_smoke_check_fails(tmp_path: Path, site) -> None:
    client = FakeClient([STABLE_7, DONE_8, {"Status": "done", "StableRevisionNumber": 7}])

    with pytest.raises(deploy.DeployError, match="revision 7 restored"):
        deploy.release(client, _settings(tmp_path), log=lambda _: None, urlopen=site, sleep=lambda _: None)
    assert client.releases() == [0, 7]


@pytest.mark.parametrize(
    ("client", "cause"),
    [
        pytest.param(FakeClient([STABLE_7, DONE_8], failing_release=7), "InternalError: busy", id="the rollback call fails"),
        pytest.param(FakeClient([STABLE_7, DONE_8, {"Status": "inprogress"}]), "did not finish within", id="the rollback outlives the timeout"),
    ],
)
def test_a_failed_rollback_still_reports_the_smoke_failure(tmp_path: Path, client: FakeClient, cause: str) -> None:
    settings = _settings(tmp_path)
    settings.release_timeout = 0

    with pytest.raises(deploy.DeployError) as raised:
        deploy.release(client, settings, log=lambda _: None, urlopen=_site(serving_build="old-build"), sleep=lambda _: None)
    message = str(raised.value)
    assert message.startswith("revision 8 failed the smoke check (GET /_next/static/build-123/_buildManifest.js returned 404)")
    assert "restoring revision 7 failed" in message and cause in message


def test_release_refuses_to_start_while_another_release_runs(tmp_path: Path) -> None:
    client = FakeClient([{"Status": "inprogress", "StableRevisionNumber": 7}])

    with pytest.raises(deploy.DeployError, match="already has a release in progress"):
        deploy.release(client, _settings(tmp_path), log=lambda _: None, urlopen=_site(), sleep=lambda _: None)
    assert client.uploads == []


def test_release_reads_credentials_only_from_the_environment(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("BYTEPLUS_ACCESS_KEY", raising=False)
    monkeypatch.setenv("BYTEPLUS_SECRET_KEY", "secret-value")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    assert deploy.main(["release", "--package", os.devnull, "--site-url", "https://site.example", "--function-id", "fn"]) == 1
    output = capsys.readouterr()
    assert "BYTEPLUS_ACCESS_KEY" in output.err
    assert "secret-value" not in output.out + output.err


# --- the workflow keeps the key away from untrusted code -----------------------------


def _workflow() -> dict:
    # BaseLoader keeps GitHub's `on` key instead of reading it as YAML 1.1's True.
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_workflow_runs_only_for_main_and_manual_dispatch() -> None:
    triggers = _workflow()["on"]

    assert set(triggers) == {"push", "workflow_dispatch"}, "pull request events must never reach the deploy job"
    assert triggers["push"]["branches"] == ["main"]


def test_build_job_runs_project_code_without_secrets() -> None:
    build = _workflow()["jobs"]["build"]

    assert "environment" not in build
    assert "secrets." not in yaml.safe_dump(build)


def test_deploy_job_holds_the_key_and_runs_only_the_standard_library_script() -> None:
    job = _workflow()["jobs"]["deploy"]

    assert job["environment"]["name"] == "website-production"
    assert job["concurrency"]["cancel-in-progress"] == "false"
    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["sparse-checkout"] == "scripts/deploy_website.py"
    commands = [step["run"] for step in job["steps"] if "run" in step]
    assert commands and all(command.startswith("python3 scripts/deploy_website.py release") for command in commands)
    assert "${{" not in "".join(commands), "pass workflow values through env, not into the shell command"


def test_push_paths_cover_everything_the_frontend_build_reads() -> None:
    paths = _workflow()["on"]["push"]["paths"]

    for prefix in scopes.FRONTEND_PREFIXES:
        expected = f"{prefix}**" if prefix.endswith("/") else prefix
        assert expected in paths, f"{prefix} is in FRONTEND_PREFIXES but does not trigger a website deploy"
    assert ".github/workflows/website-deploy.yml" in paths
    assert "scripts/deploy_website.py" in paths


# --- code owners guard every path that can reach the key -----------------------------


def _codeowners_pattern(pattern: str) -> re.Pattern[str]:
    # GitHub reads CODEOWNERS patterns with gitignore rules: a slash before the
    # last character anchors the pattern to the root, and a trailing slash
    # matches everything below a directory.
    anchored = "/" in pattern.rstrip("/")
    globs = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    body = "".join(globs.get(part, re.escape(part)) for part in re.split(r"(\*\*/|\*\*|\*|\?)", pattern.strip("/")))
    prefix = "" if anchored else "(?:.*/)?"
    suffix = "/.*" if pattern.endswith("/") else "(?:/.*)?"
    return re.compile(f"{prefix}{body}{suffix}")


def _code_owners(path: str, rules: str) -> set[str] | None:
    owners = None
    for line in rules.splitlines():
        pattern, *rule_owners = line.split("#", 1)[0].split() or [None]
        # GitHub applies the last matching rule, so a later catch-all overrides earlier owners.
        if pattern and _codeowners_pattern(pattern).fullmatch(path):
            owners = set(rule_owners)
    return owners


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/website-deploy.yml",
        ".github/workflows/a-new-workflow.yml",
        ".github/CODEOWNERS",
        "CODEOWNERS",
        "docs/CODEOWNERS",
        "scripts/deploy_website.py",
        "scripts/preview_website.sh",
    ],
)
def test_website_workflows_and_trusted_scripts_belong_to_the_website_maintainers(path: str) -> None:
    assert _code_owners(path, CODEOWNERS.read_text(encoding="utf-8")) == WEBSITE_MAINTAINERS


def test_github_reads_the_codeowners_file_these_tests_check() -> None:
    # GitHub uses the first of these it finds, which would silently replace .github/CODEOWNERS.
    assert not (REPO_ROOT / "CODEOWNERS").exists()
    assert not (REPO_ROOT / "docs" / "CODEOWNERS").exists()


@pytest.mark.parametrize(
    ("later_rule", "path"),
    [
        ("* @someone", "scripts/deploy_website.py"),
        ("/scripts/ @someone", "scripts/deploy_website.py"),
        ("*.py @someone", "scripts/deploy_website.py"),
        ("/.github/ @someone", ".github/workflows/x.yml"),
        ("**/workflows/ @someone", ".github/workflows/x.yml"),
    ],
)
def test_a_later_broader_rule_takes_the_path_over(later_rule: str, path: str) -> None:
    rules = "/scripts/deploy_website.py @YukoOshima\n/.github/workflows/ @YukoOshima\n" + later_rule

    assert _code_owners(path, rules) != {"@YukoOshima"}
    assert _code_owners("frontend/package.json", rules) in (None, {"@someone"})


def test_preview_build_is_separate_from_the_trusted_workflow_and_release() -> None:
    workflow = yaml.load(WORKFLOW.with_name("website-preview.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read", "statuses": "write"}
    assert workflow["concurrency"]["cancel-in-progress"] == "true"
    job = workflow["jobs"]["preview"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert "environment" not in job and "secrets." not in yaml.safe_dump(job)
    resolve, trusted, source, build, install, serve, retire = job["steps"]
    assert trusted["with"]["sparse-checkout"] == "scripts/preview_website.sh"
    assert "ref" not in trusted["with"]
    assert source["with"]["ref"] == serve["env"]["SHA"] == retire["env"]["SHA"] == "${{ steps.head.outputs.sha }}"
    assert source["with"]["path"] == "source"
    assert all(step["with"]["persist-credentials"] == "false" for step in (trusted, source))
    assert "GH_TOKEN" not in yaml.safe_dump([build, install])
    assert "src=$RUNNER_TEMP/build,dst=/work" in build["run"]
    assert "pnpm install --frozen-lockfile" in build["run"] and "make build-static" in build["run"]
    assert "state=pending" in resolve["run"] and "always()" in retire["if"]


@pytest.mark.skipif(os.name != "posix", reason="The preview runs on a Linux GitHub runner")
@pytest.mark.parametrize("event", ["closed", "updated", "stale", "changed_during_smoke", "smoke_failure", "api_failure"])
def test_preview_only_advertises_a_live_current_head(tmp_path: Path, event: str) -> None:
    bash = require_script_bash()
    script = shutil.copy(SCRIPT.with_name("preview_website.sh"), tmp_path)
    # Change the PR head between probes, as if the author pushed during review.
    commands = {
        "gh": """
if [[ $2 == */statuses/* ]]; then echo "$*" >> statuses; exit 0; fi
echo probe >> probes
if [[ $EVENT == api_failure ]]; then exit 1; fi
count=$(wc -l < probes)
if [[ $EVENT == stale || ($EVENT == changed_during_smoke && $count -eq 2) || $count -gt 2 ]]; then
    if [[ $EVENT != closed ]]; then echo new-sha; fi
else
    echo "$SHA"
fi
""",
        "docker": 'echo "$*" >> docker.log; if [[ $1 == inspect ]]; then echo 192.0.2.1; fi',
        "cloudflared": "[[ -z ${GH_TOKEN:-} ]] || exit 1; echo https://test-site.trycloudflare.com; exec /bin/sleep 120",
        "curl": """
echo "$*" >> requests
if [[ $* == *trycloudflare.com* ]]; then
    if [[ $EVENT == smoke_failure ]]; then echo 503; else echo 200; fi
fi
""",
        "sleep": "if [[ $1 == 1 ]]; then /bin/sleep 0.01; fi",
    }
    for name, body in commands.items():
        path = tmp_path / name
        path.write_text(f"#!{bash}\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", RUNNER_TEMP=str(tmp_path), EVENT=event, GITHUB_REPOSITORY="owner/repo", GH_TOKEN="test-token", SHA="a" * 40, PR="42", IMAGE="node")
    result = subprocess.run([bash, script], cwd=tmp_path, env=env, timeout=10)
    assert (result.returncode != 0) == (event in {"smoke_failure", "api_failure"})
    docker = (tmp_path / "docker.log").read_text().splitlines()
    assert docker[0] == "network create --internal website-preview"
    assert "--read-only" in docker[1] and "readonly" in docker[1] and "GH_TOKEN" not in docker[1]
    assert docker[-2:] == ["rm -f website-preview", "network rm website-preview"]
    if event in {"closed", "updated"}:
        status = (tmp_path / "statuses").read_text()
        assert f"statuses/{env['SHA']}" in status and "target_url=https://test-site.trycloudflare.com" in status
        requests = (tmp_path / "requests").read_text()
        assert all(f"trycloudflare.com{path}" in requests for path in ("/en/docs", "/zh/docs", "/blog"))
    else:
        assert not (tmp_path / "statuses").exists()


@pytest.mark.skipif(os.name != "posix", reason="The preview runs on a Linux GitHub runner")
@pytest.mark.parametrize(
    ("mode", "succeeds"),
    [("persistent", False), ("transient", True)],
)
def test_preview_retries_the_public_url_and_retires_it_when_it_stays_down(tmp_path: Path, mode: str, succeeds: bool) -> None:
    bash = require_script_bash()
    script = shutil.copy(SCRIPT.with_name("preview_website.sh"), tmp_path)
    commands = {
        "gh": """
if [[ $2 == */statuses/* ]]; then echo "$*" >> statuses; exit 0; fi
echo probe >> probes
if (( $(wc -l < probes) > 3 )); then echo new-sha; else echo "$SHA"; fi
""",
        "docker": 'echo "$*" >> docker.log; if [[ $1 == inspect ]]; then echo 192.0.2.1; fi',
        "cloudflared": "[[ -z ${GH_TOKEN:-} ]] || exit 1; echo https://test-site.trycloudflare.com; exec /bin/sleep 120",
        "curl": """
echo "$*" >> requests
target=
for arg in "$@"; do
    case "$arg" in http://*|https://*) target=$arg ;; esac
done
if [[ "$target" != https://test-site.trycloudflare.com* ]]; then exit 0; fi
if [[ "$target" != https://test-site.trycloudflare.com/ ]]; then echo 200; exit 0; fi
count=0
if [[ -f root_requests ]]; then count=$(cat root_requests); fi
count=$((count + 1))
echo "$count" > root_requests
if [[ "$MODE" == persistent ]]; then
    if (( count == 1 )); then echo 200; else echo 503; fi
elif (( count >= 2 && count <= 3 )); then
    echo 503
else
    echo 200
fi
""",
        "sleep": "if [[ $1 == 1 ]]; then /bin/sleep 0.01; fi",
    }
    for name, body in commands.items():
        path = tmp_path / name
        path.write_text(f"#!{bash}\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", RUNNER_TEMP=str(tmp_path), MODE=mode, GITHUB_REPOSITORY="owner/repo", GH_TOKEN="test-token", SHA="b" * 40, PR="42", IMAGE="node")
    result = subprocess.run([bash, script], cwd=tmp_path, env=env, timeout=10)
    assert (result.returncode == 0) == succeeds
    docker = (tmp_path / "docker.log").read_text().splitlines()
    assert docker[-2:] == ["rm -f website-preview", "network rm website-preview"]
    status = (tmp_path / "statuses").read_text()
    assert f"statuses/{env['SHA']}" in status and "target_url=https://test-site.trycloudflare.com" in status
    requests = (tmp_path / "requests").read_text()
    assert requests.count("http://192.0.2.1:3000/") >= 2, "the live loop still probes the healthy origin"
    public_attempts = int((tmp_path / "root_requests").read_text()) - 1
    if succeeds:
        assert public_attempts == 3, "the transient failure recovers on the next bounded retry"
        assert len((tmp_path / "probes").read_text().splitlines()) == 4
    else:
        assert public_attempts == 6, "the public URL check has a bounded number of attempts"
