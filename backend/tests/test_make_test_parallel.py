"""Exercise the backend test scheduler with offline worker doubles."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
MAKE = shutil.which("make")
SHARD_GROUPS = range(1, 9)
pytestmark = pytest.mark.skipif(MAKE is None or os.name == "nt", reason="requires POSIX make")


@pytest.fixture
def test_project(tmp_path: Path) -> Path:
    project = tmp_path / "backend"
    project.mkdir()
    shutil.copyfile(BACKEND_ROOT / "Makefile", project / "Makefile")
    (project / ".test_durations").write_text("{}\n", encoding="utf-8")
    bin_dir = project / "bin"
    bin_dir.mkdir()
    worker = project / "worker.py"
    worker.write_text(
        """import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
group = args[args.index('--group') + 1] if '--group' in args else '0'
Path(f'{group}.started').write_text(json.dumps(args), encoding='utf-8')
if group == '0':
    sys.exit(0)
if os.environ.get('EXPECT_PARALLEL') == '1':
    deadline = time.monotonic() + 10
    splits = int(args[args.index('--splits') + 1])
    while not all(Path(f'{other}.started').exists() for other in range(1, splits + 1)):
        if time.monotonic() > deadline:
            sys.exit('workers did not start concurrently')
        time.sleep(0.01)
Path(f'{group}.finished').write_text('done', encoding='utf-8')
sys.exit(7 if group == os.environ.get('FAIL_GROUP') else 0)
""",
        encoding="utf-8",
    )
    uv = bin_dir / "uv"
    uv.write_text('#!/bin/sh\nexec "$TEST_WORKER_PYTHON" "$TEST_WORKER_SCRIPT" "$@"\n', encoding="utf-8")
    uv.chmod(0o755)
    return project


def run_make(project: Path, *args: str, fail_group: str = "", parallel: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PATH": str(project / "bin") + os.pathsep + os.environ.get("PATH", ""),
        "TEST_WORKER_PYTHON": sys.executable,
        "TEST_WORKER_SCRIPT": str(project / "worker.py"),
        "EXPECT_PARALLEL": "1" if parallel else "0",
        "FAIL_GROUP": fail_group,
    }
    # Make exports command-line variables to pytest. This copied project must
    # exercise its own defaults, not the outer test runner's shard/job settings.
    for name in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "TEST_JOBS", "TEST_SPLIT", "SPLITS", "GROUP", "DURATIONS_FILE"):
        env.pop(name, None)
    return subprocess.run([MAKE, *args], cwd=project, env=env, capture_output=True, text=True, encoding="utf-8", check=False, timeout=30)


@pytest.mark.parametrize("fail_group", ["", "1"])
def test_make_test_runs_all_shards_and_reports_any_failure(test_project: Path, fail_group: str, monkeypatch) -> None:
    monkeypatch.setenv("TEST_JOBS", "2")
    result = run_make(test_project, "test", fail_group=fail_group)

    assert (result.returncode == 0) == (not fail_group), result.stdout + result.stderr
    assert {path.stem for path in test_project.glob("*.finished")} == {str(group) for group in SHARD_GROUPS}
    for group in SHARD_GROUPS:
        args = json.loads((test_project / f"{group}.started").read_text(encoding="utf-8"))
        assert args[:3] == ["run", "pytest", "-m"]
        assert args[args.index("-m") + 1] == "not live and not bundled_extension and not benchmark"
        assert "--ignore=tests/blocking_io" in args
        assert args[args.index("--splits") + 1] == str(len(SHARD_GROUPS))
        assert args[args.index("--group") + 1] == str(group)
        assert args[args.index("--splitting-algorithm") + 1] == "least_duration"
        assert "--store-durations" not in args


def test_ci_can_still_run_one_shard(test_project: Path) -> None:
    result = run_make(test_project, "test-shard", "SPLITS=8", "GROUP=8", parallel=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert {path.stem for path in test_project.glob("*.finished")} == {"8"}


def test_make_test_can_limit_concurrency(test_project: Path) -> None:
    result = run_make(test_project, "test", "TEST_JOBS=1", parallel=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert {path.stem for path in test_project.glob("*.finished")} == {str(group) for group in SHARD_GROUPS}


def test_make_test_reports_missing_durations(test_project: Path) -> None:
    (test_project / ".test_durations").unlink()

    result = run_make(test_project, "test")

    assert result.returncode != 0
    assert "make test-shard-durations" in result.stdout + result.stderr
    assert not list(test_project.glob("*.started"))


def test_file_shards_partition_before_import_and_preserve_filters(test_project: Path, monkeypatch) -> None:
    # Exercise the real pytest hooks in a tiny checkout, including an unseen file.
    scripts = test_project / "scripts"
    scripts.mkdir()
    shutil.copyfile(BACKEND_ROOT / "scripts/pytest_file_shards.py", scripts / "pytest_file_shards.py")
    (test_project / "bin/uv").write_text('#!/bin/sh\nshift 2\nexec "$TEST_WORKER_PYTHON" -m pytest -p pytest_split.plugin "$@"\n', encoding="utf-8")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    (test_project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    tests = test_project / "tests"
    (tests / "nested").mkdir(parents=True)
    (tests / "blocking_io").mkdir()
    (tests / "blocking_io/test_excluded.py").write_text("raise AssertionError('blocking I/O imported')", encoding="utf-8")
    for name in ("test_a", "test_b", "test_c", "nested/new_test"):
        (tests / f"{name}.py").write_text(
            """from pathlib import Path
import pytest

Path(Path(__file__).stem + ".imported").touch()

def test_one():
    Path(Path(__file__).stem + ".ran").touch()

@pytest.mark.live
def test_live():
    assert False
""",
            encoding="utf-8",
        )

    # A weighs 11 across two cases. The unseen file gets the median (8).
    timings = {"tests/test_a.py::one": 6, "tests/test_a.py::two": 5, "tests/test_b.py::one": 8, "tests/test_c.py::one": 4, "tests/gone.py::old": 99}
    baseline = json.dumps(timings)
    (test_project / "custom.json").write_text(baseline, encoding="utf-8")
    for group, expected in enumerate(({"test_a", "test_c"}, {"test_b", "new_test"}), start=1):
        result = run_make(test_project, "test-shard", "TEST_SPLIT=files", "SPLITS=2", f"GROUP={group}", "DURATIONS_FILE=custom.json")
        assert result.returncode == 0, result.stdout + result.stderr
        for suffix in ("imported", "ran"):
            markers = list(test_project.glob(f"*.{suffix}"))
            assert {path.stem for path in markers} == expected
            for path in markers:
                path.unlink()
    assert (test_project / "custom.json").read_text(encoding="utf-8") == baseline

    monkeypatch.setenv("PYTEST_ADDOPTS", "--splits 2 --group 1")
    result = run_make(test_project, "test-shard", "TEST_SPLIT=files", "SPLITS=2", "GROUP=1")
    assert result.returncode != 0
    assert "cannot be split again" in result.stderr
    assert not list(test_project.glob("*.imported"))
