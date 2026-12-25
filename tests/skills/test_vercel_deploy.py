"""Offline regressions for the vercel-deploy packaging step.

A fake ``curl`` on PATH keeps the tarball the script would upload, so each case
checks exactly what would reach the public deployment.
"""

import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "skills/public/vercel-deploy/scripts/deploy.sh"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The deploy script and the curl double require Bash")

# Records each call and keeps the uploaded tarball instead of sending it.
FAKE_CURL = """#!/bin/bash
echo called >> "$CURL_LOG"
for arg in "$@"; do
    case "$arg" in
        file=@*) cp "${arg#file=@}" "$UPLOAD_COPY" ;;
        framework=*) printf '%s' "${arg#framework=}" > "$FRAMEWORK_COPY" ;;
    esac
done
echo '{"previewUrl":"https://preview.invalid","claimUrl":"https://claim.invalid"}'
"""


def _run(tmp_path: Path, target: Path, **extra_env: str) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL, encoding="utf-8", newline="\n")
    curl.chmod(0o755)
    upload = tmp_path / "uploaded.tgz"
    log = tmp_path / "curl.log"
    caller_path = extra_env.pop("PATH", os.environ["PATH"])
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{caller_path}",
        "UPLOAD_COPY": str(upload),
        "FRAMEWORK_COPY": str(tmp_path / "framework.txt"),
        "CURL_LOG": str(log),
        # macOS bsdtar otherwise adds AppleDouble "._*" entries for extended
        # attributes, with or without this change.
        "COPYFILE_DISABLE": "1",
        # GNU tar reads extra options from here; keep a developer's setting out.
        "TAR_OPTIONS": "",
        **extra_env,
    }
    result = subprocess.run(
        ["bash", str(DEPLOY), str(target)],
        check=False,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    return result, upload, log


def _members(upload: Path) -> set[str]:
    with tarfile.open(upload) as archive:
        return {name.removeprefix("./").rstrip("/") for name in archive.getnames()} - {"", "."}


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_directory_deploy_leaves_environment_files_out_of_the_upload(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _write(
        project,
        {
            "index.html": "<h1>site</h1>",
            "assets/app.js": "console.log(1)",
            "assets/x.env": "not an environment file",
            ".env": "OPENAI_API_KEY=sk-canary",
            ".env.local": "STRIPE_SECRET=sk_canary",
            ".env.production": "DB_URL=canary",
            ".env.example": "OPENAI_API_KEY=",
            "api/.env.development": "TOKEN=canary",
            # A Python virtualenv named .env is skipped as a whole.
            "tools/.env/bin/activate": "export VIRTUAL_ENV=.env",
        },
    )

    result, upload, _log = _run(tmp_path, project)

    assert result.returncode == 0, result.stderr
    assert _members(upload) == {"index.html", "assets", "assets/app.js", "assets/x.env", "api", "tools"}
    assert (project / ".env").read_text(encoding="utf-8") == "OPENAI_API_KEY=sk-canary"
    listed = result.stderr.split("Leaving environment files out of the deployment:\n", 1)[1]
    listed = {line.strip() for line in listed.splitlines() if line.startswith("  ")}
    assert listed == {".env", ".env.local", ".env.production", ".env.example", "api/.env.development", "tools/.env"}


def test_tar_options_from_the_environment_cannot_disable_the_excludes(tmp_path: Path) -> None:
    # GNU tar applies TAR_OPTIONS to every call, and --anchored makes the
    # excludes match nothing. bsdtar and busybox tar ignore the variable.
    project = tmp_path / "project"
    _write(project, {"index.html": "<h1>site</h1>", ".env": "KEY=canary", "api/.env.local": "KEY=canary"})

    result, upload, _log = _run(tmp_path, project, TAR_OPTIONS="--anchored")

    assert result.returncode == 0, result.stderr
    assert _members(upload) == {"index.html", "api"}


def test_static_rename_changes_only_the_deployment_copy(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _write(project, {"report.html": "<h1>report</h1>"})

    result, upload, _log = _run(tmp_path, project)

    assert result.returncode == 0, result.stderr
    assert _members(upload) == {"index.html"}
    assert sorted(path.name for path in project.iterdir()) == ["report.html"]
    assert "environment files" not in result.stderr


def test_static_project_without_html_counts_zero_files(tmp_path: Path) -> None:
    # The old count printed "0" twice and made the test builtin fail with
    # "integer expression expected".
    project = tmp_path / "project"
    _write(project, {"robots.txt": "User-agent: *"})

    result, upload, _log = _run(tmp_path, project)

    assert result.returncode == 0, result.stderr
    assert "integer expression expected" not in result.stderr
    assert _members(upload) == {"robots.txt"}


def _tarball(path: Path, names: list[str]) -> Path:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in names:
            data = b"canary"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    path.write_bytes(buffer.getvalue())
    return path


@pytest.mark.parametrize("member", ["./.env", "site/.env.local", ".env/bin/activate"])
def test_tarball_with_environment_files_is_refused_before_upload(tmp_path: Path, member: str) -> None:
    tarball = _tarball(tmp_path / "project.tgz", ["./index.html", member])

    result, upload, log = _run(tmp_path, tarball)

    assert result.returncode == 1
    assert "contains environment files" in result.stderr
    assert not log.exists() and not upload.exists()


def test_tarball_without_environment_files_is_uploaded_unchanged(tmp_path: Path) -> None:
    tarball = _tarball(tmp_path / "project.tgz", ["./index.html", "./.envrc.d/note", "./x.env"])

    result, upload, _log = _run(tmp_path, tarball)

    assert result.returncode == 0, result.stderr
    assert upload.read_bytes() == tarball.read_bytes()


def test_unreadable_tarball_is_not_uploaded(tmp_path: Path) -> None:
    tarball = tmp_path / "project.tgz"
    tarball.write_bytes(b"not a gzip archive")

    result, _upload, log = _run(tmp_path, tarball)

    assert result.returncode == 1
    assert "cannot list" in result.stderr
    assert not log.exists()


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads files regardless of mode")
def test_unreadable_project_file_stops_the_deploy(tmp_path: Path) -> None:
    # Staging goes through an intermediate archive, so a failed read is fatal
    # instead of being hidden as the first command of a pipeline.
    project = tmp_path / "project"
    _write(project, {"index.html": "<h1>site</h1>", "secret.txt": "x"})
    (project / "secret.txt").chmod(0)
    try:
        result, _upload, log = _run(tmp_path, project)
    finally:
        (project / "secret.txt").chmod(0o644)

    assert result.returncode != 0
    assert not log.exists()


@pytest.mark.parametrize(
    ("package_json", "expected_framework"),
    [
        ('{"dependencies":{"@remix-run/react":"^2.15.0"},"devDependencies":{"vite":"^5.4.0"}}', "remix"),
        ('{"dependencies":{"@react-router/node":"^7.1.0"},"devDependencies":{"@react-router/dev":"^7.1.0","vite":"^6.0.0"}}', "react-router"),
        (
            '{"scripts":{"build":"shopify hydrogen build"},"dependencies":{"@shopify/hydrogen":"^2024.7.0","@remix-run/react":"^2.12.0"}}',
            "hydrogen",
        ),
        (
            '{"scripts":{"build":"shopify hydrogen build"},"dependencies":{"@shopify/hydrogen":"^2025.1.0","@react-router/node":"^7.1.0","@react-router/dev":"^7.1.0"}}',
            "hydrogen",
        ),
        ('{"devDependencies":{"@redwoodjs/core":"^8.4.0"}}', "redwoodjs"),
        ('{"dependencies":{"@polymer/polymer":"^3.5.0"}}', "polymer"),
        ('{"dependencies":{"@sanity/cli":"^2.35.0"}}', "sanity"),
        (
            '{"scripts":{"build":"sanity build"},"devDependencies":{"@sanity/cli":"^2.35.0","vite":"^6.0.0"}}',
            "sanity",
        ),
        (
            '{"scripts":{"build":"vite build","codegen":"sanity typegen generate"},"devDependencies":{"@sanity/cli":"^3.60.0","vite":"^6.0.0"}}',
            "vite",
        ),
        ('{"dependencies":{"sanity":"^3.60.0","@sanity/vision":"^3.60.0"}}', "sanity-v3"),
        ('{"devDependencies":{"@storybook/react-vite":"^8.4.0","vite":"^5.4.0"}}', "storybook"),
        (
            '{"scripts":{"build":"storybook build"},"devDependencies":{"@storybook/react-vite":"^8.4.0","vite":"^5.4.0"}}',
            "storybook",
        ),
        (
            '{"scripts":{"build":"vite build","storybook":"storybook dev"},"devDependencies":{"@storybook/react-vite":"^8.4.0","vite":"^5.4.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"vite build --mode storybook"},"devDependencies":{"@storybook/react-vite":"^8.4.0","vite":"^5.4.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"./node_modules/.bin/vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"NODE_ENV=production ./node_modules/.bin/vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"echo Skipping sanity build && vite build"},"devDependencies":{"vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"echo Skipping react-router build && vite build"},"devDependencies":{"vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"echo \\"foo && sanity build\\" && ./node_modules/.bin/vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"tsc -b\\nvite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"echo \\"line1\\nvite build\\" && sanity build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "sanity",
        ),
        (
            '{"scripts":{"build":"echo \'line1\\nsanity build\'\\nvite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"pnpm --filter web exec vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"npm exec --package vite -- vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"npm exec --package sanity -- vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"pnpm --filter sanity build"},"devDependencies":{"vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"yarn run vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"bun run vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"yarn run lint vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "sanity",
        ),
        (
            '{"scripts":{"vite":"echo noop","build":"yarn run vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","vite":"^6.0.0"}}',
            "sanity",
        ),
        (
            '{"scripts":{"build":">build.log vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"2>/dev/null vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "vite",
        ),
        (
            '{"scripts":{"build":"echo \\">\\" vite build && sanity build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "sanity",
        ),
        (
            '{"scripts":{"build":"storybook build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "storybook",
        ),
        (
            '{"scripts":{"build":"sanity build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "sanity",
        ),
        (
            '{"scripts":{"build":"./node_modules/.bin/build-storybook -o dist"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}',
            "storybook",
        ),
        (
            '{"scripts":{"build":"./node_modules/.bin/react-router build"},"devDependencies":{"vite":"^6.0.0"}}',
            "react-router",
        ),
        ('{"dependencies":{"react":"^19.0.0","@sanity/client":"^6.22.0"},"devDependencies":{"vite":"^6.0.0"}}', "vite"),
        ('{"dependencies":{"react":"^19.0.0","@remix-run/router":"^1.21.0"},"devDependencies":{"vite":"^6.0.0"}}', "vite"),
        ('{"dependencies":{"react":"^19.0.0","@react-router/dom":"^7.1.0"},"devDependencies":{"vite":"^6.0.0"}}', "vite"),
        ('{"dependencies":{"react":"^19.0.0","@storybook/icons":"^1.2.0"},"devDependencies":{"vite":"^6.0.0"}}', "vite"),
        ('{"dependenc\\u0069es":{"next":"^14.1.0"}}', "nextjs"),
        ('{"devDependencies":{"@remix-run/\\u0072eact":"^2.15.0","vite":"^5.4.0"}}', "remix"),
        (
            '{\n  "name": "next",\n  "description": "say \\"next\\" {gatsby}",\n  "scripts": {"next": "vite build"},\n  "peerDependencies": {"gatsby": "^5.0.0"},\n  "devDependencies": {"vite": "^6.0.0"}\n}\n',
            "vite",
        ),
        ('{"name":"astro","scripts":{"express":"node server.js"}}', "null"),
        ("{}", "null"),
    ],
)
def test_framework_detection_reads_dependency_keys_and_framework_packages(
    tmp_path: Path, package_json: str, expected_framework: str
) -> None:
    project = tmp_path / "project"
    _write(project, {"package.json": package_json, "index.js": "export default {};\n"})

    result, _upload, _log = _run(tmp_path, project)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "framework.txt").read_text(encoding="utf-8") == expected_framework


def _restricted_shell_bin(root: Path, *, include_awk: bool, python_name: str | None = None) -> Path:
    suffix = python_name or ("with_awk" if include_awk else "no_awk")
    shell_bin = root / f"shell_{suffix}"
    shell_bin.mkdir()
    tools = [
        "bash", "basename", "cat", "cp", "cut", "find", "grep", "gzip", "head",
        "mkdir", "mktemp", "mv", "pwd", "rm", "sed", "sh", "tar", "tr", "wc",
    ]
    if include_awk:
        tools.append("awk")
    for tool in tools:
        if target := shutil.which(tool):
            (shell_bin / tool).symlink_to(target)
    if python_name:
        (shell_bin / python_name).symlink_to(sys.executable)
    return shell_bin


def test_restricted_path_without_python_or_node_uses_awk_fallback_and_preserves_static_html(
    tmp_path: Path,
) -> None:
    awk_path = str(_restricted_shell_bin(tmp_path, include_awk=True))
    no_parser_path = str(_restricted_shell_bin(tmp_path, include_awk=False))
    awk_cases = [
        ('{"dependencies":{"next":"^14.1.0"}}', "nextjs"),
        ('{"devDependencies":{"vite":"^6.0.0"}}', "vite"),
        ('{"dependenc\\u0069es":{"next":"^14.1.0"}}', "nextjs"),
        ('{"scripts":{"build":"vite build --mode storybook"},"devDependencies":{"@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"./node_modules/.bin/vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"echo Skipping sanity build && vite build"},"devDependencies":{"vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"echo Skipping react-router build && vite build"},"devDependencies":{"vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"tsc -b\\nvite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"echo \\"line1\\nvite build\\" && sanity build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "sanity"),
        ('{"scripts":{"build":"pnpm --filter web exec vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"npm exec --package vite -- vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"yarn run vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"bun run vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"yarn run lint vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "sanity"),
        ('{"scripts":{"build":">build.log vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"2>/dev/null vite build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "vite"),
        ('{"scripts":{"build":"storybook build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "storybook"),
        ('{"scripts":{"build":"sanity build"},"devDependencies":{"@sanity/cli":"^3.60.0","@storybook/react-vite":"^8.4.0","vite":"^6.0.0"}}', "sanity"),
        ("{}", "null"),
    ]
    for idx, (pkg_json, expected) in enumerate(awk_cases):
        case_dir = tmp_path / f"awk_case_{idx}"
        case_dir.mkdir()
        _write(case_dir / "project", {"package.json": pkg_json, "index.js": "export default {};\n"})
        result, _upload, _log = _run(case_dir, case_dir / "project", PATH=awk_path)
        assert result.returncode == 0, result.stderr
        assert (case_dir / "framework.txt").read_text(encoding="utf-8") == expected

    # If no JSON parser at all (not even awk) is available for a package.json project,
    # fail with a clear diagnostic before uploading instead of sending framework=null.
    no_parser_case = tmp_path / "no_parser_pkg"
    no_parser_case.mkdir()
    _write(no_parser_case / "project", {"package.json": '{"dependencies":{"next":"^14.1.0"}}'})
    failed, upload, log = _run(no_parser_case, no_parser_case / "project", PATH=no_parser_path)
    assert failed.returncode == 1
    assert "cannot parse" in failed.stderr
    assert not log.exists() and not upload.exists()

    # Static HTML projects without package.json keep deploying under restricted PATH.
    static_case = tmp_path / "static_no_parser"
    static_case.mkdir()
    _write(static_case / "project", {"report.html": "<h1>static</h1>"})
    result, upload, _log = _run(static_case, static_case / "project", PATH=no_parser_path)
    assert result.returncode == 0, result.stderr
    assert _members(upload) == {"index.html"}
    assert (static_case / "framework.txt").read_text(encoding="utf-8") == "null"


@pytest.mark.parametrize("parser_mode", ["python3", "python", "awk"])
@pytest.mark.parametrize(
    "bad_json",
    [
        '{"dependencies":{"next":"^14.1.0"},}',
        '{"dependencies":{"next":"^14.1.0",}}',
        '{"dependencies":{"next":"^14.1.0"}',
        '{"dependencies":{"next":"^14.1.0"}} trailing',
        '["not", "an", "object"]',
        "",
    ],
)
def test_malformed_package_json_fails_before_upload_across_parsers(
    tmp_path: Path, parser_mode: str, bad_json: str
) -> None:
    if parser_mode == "awk":
        parser_path = str(_restricted_shell_bin(tmp_path, include_awk=True))
    else:
        parser_path = str(_restricted_shell_bin(tmp_path, include_awk=False, python_name=parser_mode))

    project = tmp_path / "project"
    _write(project, {"package.json": bad_json, "index.js": "export default {};\n"})

    result, upload, log = _run(tmp_path, project, PATH=parser_path)

    assert result.returncode == 1
    assert "cannot parse" in result.stderr
    assert not log.exists() and not upload.exists()


@pytest.mark.parametrize("parser_mode", ["python3", "python", "awk"])
@pytest.mark.parametrize(
    "bad_bytes",
    [
        b'{"description":"caf\xe9","dependencies":{"next":"^14.1.0"}}',
        b'{"description":"overlong \xc0\xaf","dependencies":{"next":"^14.1.0"}}',
        b'{"description":"surrogate \xed\xa0\x80","dependencies":{"next":"^14.1.0"}}',
        b'{"description":"stray \x80","dependencies":{"next":"^14.1.0"}}',
    ],
)
def test_malformed_utf8_package_json_fails_before_upload_across_parsers(
    tmp_path: Path, parser_mode: str, bad_bytes: bytes
) -> None:
    if parser_mode == "awk":
        parser_path = str(_restricted_shell_bin(tmp_path, include_awk=True))
    else:
        parser_path = str(_restricted_shell_bin(tmp_path, include_awk=False, python_name=parser_mode))

    project = tmp_path / "project"
    project.mkdir()
    (project / "package.json").write_bytes(bad_bytes)
    (project / "index.js").write_text("export default {};\n", encoding="utf-8")

    result, upload, log = _run(tmp_path, project, PATH=parser_path)

    assert result.returncode == 1
    assert "cannot parse" in result.stderr
    assert not log.exists() and not upload.exists()


@pytest.mark.parametrize(
    ("stub_name", "stub_body"),
    [
        ("python3", "#!/bin/bash\nprintf 'B:\\n'\nexit 1\n"),
        ("python3", "#!/bin/bash\nprintf 'B:\\n'\nexit 0\n"),
        ("awk", "#!/bin/bash\nprintf 'B:\\n'\nexit 1\n"),
        ("awk", "#!/bin/bash\nprintf 'B:\\n'\nexit 0\n"),
    ],
)
def test_partial_or_failing_parser_output_stops_before_upload(
    tmp_path: Path, stub_name: str, stub_body: str
) -> None:
    shell_bin = _restricted_shell_bin(tmp_path, include_awk=(stub_name == "python3"))
    stub = shell_bin / stub_name
    stub.write_text(stub_body, encoding="utf-8", newline="\n")
    stub.chmod(0o755)

    project = tmp_path / "project"
    _write(project, {"package.json": '{"dependencies":{"next":"^14.1.0"}}', "index.js": "export default {};\n"})

    result, upload, log = _run(tmp_path, project, PATH=str(shell_bin))

    assert result.returncode == 1
    assert "cannot parse" in result.stderr
    assert not log.exists() and not upload.exists()
