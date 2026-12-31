"""Exercise the backend test scheduler with offline worker doubles."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from support.shell import require_script_bash

BACKEND_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = BACKEND_ROOT.parent / ".github/workflows"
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


@pytest.mark.parametrize(("fail_file", "recovers"), [("", False), ("test_3", False), ("test_3", True)])
def test_ci_runner_isolates_its_workers_and_reports_any_failure(real_pytest: Path, fail_file: str, recovers: bool, monkeypatch, capfd) -> None:
    from scripts import ci_test_workers

    shutil.copyfile(BACKEND_ROOT / "scripts/pytest_file_shards.py", real_pytest / "scripts/pytest_file_shards.py")
    for index in range(4):
        (real_pytest / f"tests/test_{index}.py").write_text(
            """import os
from pathlib import Path

def test_one():
    name = Path(__file__).stem
    marker = Path(f"{name}.redis")
    again = marker.exists()
    if not again:
        marker.write_text(os.environ["DEER_FLOW_TEST_REDIS_URL"])
    assert name != os.environ["FAIL_FILE"] or (again and os.environ["RECOVERS"])
""",
            encoding="utf-8",
        )
    monkeypatch.chdir(real_pytest)
    monkeypatch.setattr(ci_test_workers.os, "cpu_count", lambda: 2)
    monkeypatch.delenv("TEST_POSTGRES_URI", raising=False)
    monkeypatch.setenv("PATH", str(real_pytest / "bin") + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TEST_WORKER_PYTHON", sys.executable)
    monkeypatch.setenv("FAIL_FILE", fail_file)
    monkeypatch.setenv("RECOVERS", "1" if recovers else "")
    for name in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES"):
        monkeypatch.delenv(name, raising=False)

    results = [ci_test_workers.main(runner, 2) for runner in (1, 2)]

    # Four files over two runners with two workers: each file runs once, and the
    # workers that share a runner never share a Redis database.
    seen = [path.read_text(encoding="utf-8") for path in real_pytest.glob("*.redis")]
    assert sorted(seen) == ["redis://localhost:6379/14"] * 2 + ["redis://localhost:6379/15"] * 2
    assert sum(results) == (bool(fail_file) and not recovers)
    output = capfd.readouterr().out
    assert ("FAILED tests/test_3.py::test_one" in output) == bool(fail_file)
    assert ("::warning title=Flaky test::tests/test_3.py::test_one" in output) == recovers


@pytest.mark.parametrize(
    ("log", "expected"),
    [
        ("FAILED tests/test_a.py::test_x[a b] - boom - bang\n1 failed, 3 passed in 2.10s\nmake: *** [Makefile:62: test-shard] Error 1\n", ["tests/test_a.py::test_x[a b]"]),
        ("ERROR tests/test_a.py - ImportError\n1 error in 0.10s\nmake: *** [Makefile:62: test-shard] Error 2\n", []),
        ("FAILED tests/test_a.py::test_x\n2 failed in 2.10s\nmake: *** [Makefile:62: test-shard] Error 1\n", []),
        ("FAILED tests/test_a.py::test_x\n", []),
    ],
    ids=["failed-test", "collection-error", "incomplete-summary", "killed"],
)
def test_ci_runner_retries_only_complete_lists_of_failed_tests(log: str, expected: list[str]) -> None:
    from scripts import ci_test_workers

    assert ci_test_workers.failed_tests(log) == expected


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


@pytest.fixture
def real_pytest(test_project: Path, monkeypatch) -> Path:
    scripts = test_project / "scripts"
    scripts.mkdir()
    (test_project / "bin/uv").write_text('#!/bin/sh\nshift 2\nexec "$TEST_WORKER_PYTHON" -m pytest -p pytest_split.plugin "$@"\n', encoding="utf-8")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    (test_project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    tests = test_project / "tests"
    (tests / "nested").mkdir(parents=True)
    (tests / "blocking_io").mkdir()
    (tests / "blocking_io/test_excluded.py").write_text("raise AssertionError('blocking I/O imported')", encoding="utf-8")
    return test_project


def test_file_shards_partition_before_import_and_preserve_filters(real_pytest: Path, monkeypatch) -> None:
    # Exercise the real pytest hooks in a tiny checkout, including an unseen file.
    test_project = real_pytest
    tests = test_project / "tests"
    shutil.copyfile(BACKEND_ROOT / "scripts/pytest_file_shards.py", test_project / "scripts/pytest_file_shards.py")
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


def test_maintenance_measures_only_selected_cases_without_changing_baseline(real_pytest: Path) -> None:
    project = real_pytest
    shutil.copyfile(BACKEND_ROOT / "scripts/shard_durations.py", project / "scripts/shard_durations.py")
    (project / "tests/test_example.py").write_text(
        """import os
import pytest

@pytest.mark.parametrize("i", range(4))
def test_offline(i):
    assert "DURATIONS_FILE" not in os.environ

@pytest.mark.skip
def test_skipped(): pass

@pytest.mark.live
def test_live(): assert False

@pytest.mark.benchmark
def test_benchmark(): assert False

@pytest.mark.bundled_extension
def test_extension(): assert False
""",
        encoding="utf-8",
    )
    baseline = '{"tests/test_example.py::test_offline[2]": 20, "tests/removed.py::test_old": 7}'
    (project / ".test_durations").write_text(baseline, encoding="utf-8")
    targets = "TEST_SHARD_TARGETS=test-shard-1 test-shard-2"
    result = run_make(project, "test-shard-manifest", targets, "MANIFEST=manifest.json")
    assert result.returncode == 0, result.stdout + result.stderr
    groups = json.loads((project / "manifest.json").read_text(encoding="utf-8"))
    assert len(groups) == 2
    assert sorted(groups[0] + groups[1]) == [f"tests/test_example.py::test_offline[{i}]" for i in range(4)] + ["tests/test_example.py::test_skipped"]
    for shard, expected in enumerate(groups, 1):
        result = run_make(project, "test-shard-sample", targets, f"GROUP={shard}", f"SAMPLE_FILE=group-{shard}.json")
        assert result.returncode == 0, result.stdout + result.stderr
        timings = json.loads((project / f"group-{shard}.json").read_text(encoding="utf-8"))
        assert timings.keys() == set(expected)
    assert (project / ".test_durations").read_text(encoding="utf-8") == baseline


@pytest.fixture
def unit_job():
    return yaml.safe_load((WORKFLOWS / "backend-unit-tests.yml").read_text(encoding="utf-8"))["jobs"]["backend-unit-tests"]


def test_step_ratio_recognizes_the_unit_workflow_matrix(unit_job):
    from scripts.shard_durations import step_ratio

    matrix = unit_job["strategy"]["matrix"]
    splits = len(matrix["shard"])
    template = next(step["name"] for step in unit_job["steps"] if "ci_test_workers.py" in step.get("run", ""))

    jobs = []
    for shard in matrix["shard"]:
        name = template.replace("${{ matrix.shard }}", str(shard)).replace("${{ strategy.job-total }}", str(splits))
        seconds = 12 if shard == 1 else 10
        step = {"name": name, "started_at": "2026-01-01T00:00:00Z", "completed_at": f"2026-01-01T00:00:{seconds}Z", "conclusion": "success"}
        jobs.append({"conclusion": "success", "steps": [{"name": "Install backend dependencies"}, step]})
    assert step_ratio(jobs) == 1.2
    assert step_ratio(jobs[:-1]) is None
    assert step_ratio(jobs + jobs) is None


def test_refresh_only_on_drift_or_age():
    from scripts.shard_durations import refresh_reason

    assert not refresh_reason(5, 100, 100, [50], [1.3, 1.2, 1.3])
    assert not refresh_reason(0, 100, 100, [50], [1.3, None, 1.3])
    assert refresh_reason(6, 100, 100, [50], [])
    assert refresh_reason(0, 100, 100, [1, 49], [])
    assert refresh_reason(0, 100, 100, [50], [1.3, 1.3, 1.3])


def test_refresh_requires_three_complete_partitions_before_writing_medians(tmp_path: Path):
    from scripts.shard_durations import main, projected_loads

    (tmp_path / "manifest.json").write_text('[["a", "b"], ["c"]]', encoding="utf-8")
    for sample, seconds in enumerate((100, 2, 4), 1):
        (tmp_path / f"sample-{sample}-1.json").write_text(json.dumps({"a": seconds, "b": 1}), encoding="utf-8")
        (tmp_path / f"sample-{sample}-2.json").write_text('{"c": 3}', encoding="utf-8")
    last = tmp_path / "sample-3-2.json"
    last.unlink()
    output = tmp_path / "durations.json"
    with pytest.raises(FileNotFoundError):
        main("combine", tmp_path)
    for invalid in ("{}", '{"c": 1, "a": 2}', '{"c": 1, "c": 2}', '{"c": true}', '{"c": NaN}', '{"c": -1}'):
        last.write_text(invalid, encoding="utf-8")
        with pytest.raises(ValueError):
            main("combine", tmp_path)
        assert not output.exists()
    last.write_text('{"c": 3}', encoding="utf-8")
    main("combine", tmp_path)
    durations = json.loads(output.read_text(encoding="utf-8"))
    assert durations == {"a": 4, "b": 1, "c": 3}
    assert projected_loads(durations, 2) == [4, 4]


@pytest.fixture
def maintenance():
    return yaml.safe_load((WORKFLOWS / "backend-test-durations.yml").read_text(encoding="utf-8"))


def test_maintenance_matches_unit_test_services_and_isolates_publication(maintenance, unit_job):
    assert set(maintenance[True]) == {"schedule", "workflow_dispatch"}
    assert maintenance["permissions"] == {"contents": "read"}
    jobs = maintenance["jobs"]
    for name in ("plan", "measure"):
        assert jobs[name]["services"] == unit_job["services"]
        assert jobs[name]["env"] == unit_job["env"]
        assert all(value == "read" for value in jobs[name].get("permissions", {}).values())
    assert jobs["measure"]["strategy"]["matrix"]["sample"] == [1, 2, 3]
    assert jobs["combine"]["needs"] == "measure"
    assert maintenance[True]["workflow_dispatch"]["inputs"]["publish"]["default"] is False
    assert jobs["publish"]["if"] == "github.repository == 'bytedance/deer-flow' && github.ref == 'refs/heads/main' && github.event_name == 'workflow_dispatch' && inputs.publish"
    assert jobs["publish"]["needs"] == "combine"
    assert jobs["publish"]["permissions"] == {"contents": "write", "pull-requests": "write"}


def test_duration_jobs_use_one_revision(maintenance):
    for job in maintenance["jobs"].values():
        (checkout,) = [step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        assert checkout.get("with", {}).get("ref") == "${{ github.sha }}"


def test_publication_stops_when_main_adds_a_test_without_updating_timings(maintenance, tmp_path: Path):
    if not shutil.which("git"):
        pytest.skip("git is not installed")

    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args], cwd=tmp_path, env=env, text=True).strip()

    git("init", "-q", "-b", "main")
    backend = tmp_path / "backend"
    (backend / "tests").mkdir(parents=True)
    (backend / ".test_durations").write_text("{}\n", encoding="utf-8", newline="\n")
    git("add", "backend")
    git("commit", "-qm", "baseline")
    measured = git("rev-parse", "HEAD")
    git("clone", "-q", ".", "worker")
    (backend / "tests/test_added.py").write_text("def test_added(): pass\n", encoding="utf-8", newline="\n")
    git("add", "backend")
    git("commit", "-qm", "new test")
    current = git("rev-parse", "HEAD")

    # An unchanged candidate would be a successful no-op if only the baseline were checked.
    (tmp_path / "candidate").mkdir()
    shutil.copyfile(backend / ".test_durations", tmp_path / "candidate/durations.json")
    summary = tmp_path / "summary"
    env.update(GITHUB_SHA=measured, GITHUB_STEP_SUMMARY=str(summary), RUNNER_TEMP=str(tmp_path))
    script = maintenance["jobs"]["publish"]["steps"][-1]["run"]
    result = subprocess.run([require_script_bash(), "-e", "-c", script], cwd=tmp_path / "worker", env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 1 and summary.exists(), result.stderr
    report = summary.read_text(encoding="utf-8")
    assert measured in report and current in report
