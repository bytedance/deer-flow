"""Exercise the public skill creation and packaging commands."""

import io
import os
import re
import runpy
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

SKILL_CREATOR = Path(__file__).resolve().parents[2] / "skills/public/skill-creator"


def _symlink_or_skip(link: Path, target: Path | str, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError:
        pytest.skip("symlink creation is unavailable on this host (on Windows it requires Developer Mode or elevation)")


def run_cli(script, *args, cwd, entrypoint="script", encoding="utf-8"):
    command = [str(SKILL_CREATOR / "scripts" / f"{script}.py")]
    if entrypoint == "module":
        command = ["-m", f"scripts.{script}"]
        cwd = SKILL_CREATOR
    env = {**os.environ, "PYTHONIOENCODING": encoding}
    env.pop("PYTHONPATH", None)
    return subprocess.run(
        [sys.executable, "-B", *command, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        encoding=encoding,
        timeout=15,
    )


@pytest.mark.parametrize("script", ["init_skill", "package_skill"])
def test_missing_arguments_report_error_and_show_usage(tmp_path, script):
    result = run_cli(script, cwd=tmp_path)
    assert result.returncode == 1
    assert "Error:" in result.stderr
    assert "Usage:" in result.stdout


@pytest.mark.parametrize("entrypoint", ["script", "module"])
@pytest.mark.parametrize("valid", [True, False], ids=["valid", "invalid"])
@pytest.mark.parametrize(
    ("encoding", "display_name"),
    [
        ("utf-8", "café-茶.txt"),
        ("cp1252", r"café-\u8336.txt"),
        ("ascii", r"caf\xe9-\u8336.txt"),
    ],
)
def test_packager_cli(tmp_path, entrypoint, valid, encoding, display_name):
    skill = tmp_path / "example-skill"
    skill.mkdir()
    content = "---\nname: example-skill\ndescription: Example skill.\n---\n"
    if not valid:
        content = "# Missing frontmatter\n"
    (skill / "SKILL.md").write_text(content, encoding="utf-8", newline="\n")
    asset = skill / "café-茶.txt"
    asset.write_bytes(b"example")
    output = tmp_path / "dist"
    result = run_cli(
        "package_skill",
        skill,
        output,
        cwd=tmp_path,
        entrypoint=entrypoint,
        encoding=encoding,
    )

    assert result.returncode == (0 if valid else 1), result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    archive = output / "example-skill.skill"
    if valid:
        assert result.stderr == ""
        assert "Successfully packaged skill" in result.stdout
        assert display_name in result.stdout
        with zipfile.ZipFile(archive) as package:
            assert package.read("example-skill/SKILL.md").decode("utf-8") == content
            assert package.read(f"example-skill/{asset.name}") == b"example"
    else:
        assert "Successfully packaged skill" not in result.stdout
        assert "Validation failed: No YAML frontmatter found" in result.stderr
        assert "Please fix the validation errors" in result.stderr
        assert "Validation failed" not in result.stdout
        assert "Please fix the validation errors" not in result.stdout
        assert not archive.exists()


@pytest.mark.parametrize(
    "error", [io.UnsupportedOperation, NotImplementedError, TypeError]
)
def test_packager_accepts_stdout_with_fixed_settings(tmp_path, monkeypatch, error):
    class FixedOutput(io.StringIO):
        def reconfigure(self, **kwargs):
            raise error("cannot change output settings")

    skill = tmp_path / "example-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: example-skill\ndescription: Example skill.\n---\n", encoding="utf-8"
    )
    script = SKILL_CREATOR / "scripts" / "package_skill.py"
    monkeypatch.syspath_prepend(str(script.parent))
    monkeypatch.setattr(sys, "argv", [str(script), str(skill), str(tmp_path)])
    output = FixedOutput()
    monkeypatch.setattr(sys, "stdout", output)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(script), run_name="__main__")
    assert exc.value.code == 0
    assert "Successfully packaged skill" in output.getvalue()
    assert zipfile.is_zipfile(tmp_path / "example-skill.skill")


@pytest.mark.parametrize(("source", "diagnostic"), [
    ("missing", "Skill folder not found"),
    ("file.txt", "Path is not a directory"),
    (".", "SKILL.md not found"),
])
def test_packager_reports_input_errors_on_stderr(tmp_path, source, diagnostic):
    (tmp_path / "file.txt").touch()
    result = run_cli("package_skill", tmp_path / source, cwd=tmp_path)
    assert result.returncode == 1
    assert diagnostic in result.stderr
    assert diagnostic not in result.stdout


@pytest.mark.parametrize("name", ["example-" + "2" * 32, "com0", "nul-report"])
def test_init_creates_skill_under_requested_root(tmp_path, name):
    root = tmp_path / "skills"
    result = run_cli("init_skill", name, "--path", root, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == ""
    assert "initialized successfully" in result.stdout
    skill = root / name
    assert (skill / "scripts" / "example.py").is_file()
    assert (skill / "references" / "api_reference.md").is_file()
    assert (skill / "assets" / "example_asset.txt").is_file()
    manifest = skill / "SKILL.md"
    assert name in manifest.read_text(encoding="utf-8")

    manifest.write_text("Edited by the author.\n", encoding="utf-8")
    result = run_cli("init_skill", name, "--path", root, cwd=tmp_path)
    assert result.returncode == 1
    assert manifest.read_text(encoding="utf-8") == "Edited by the author.\n"


@pytest.mark.parametrize("name", ["on", "2026", "null", "demo"])
def test_init_preserves_skill_name_when_packaging(tmp_path, name):
    result = run_cli("init_skill", name, "--path", tmp_path, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr

    skill = tmp_path / name
    manifest = skill / "SKILL.md"
    content = manifest.read_text(encoding="utf-8-sig")
    assert yaml.safe_load(content.split("---", 2)[1])["name"] == name

    content = re.sub(r"(?m)^description: .*", "description: Example skill.", content, count=1)
    manifest.write_text(content, encoding="utf-8")
    result = run_cli("package_skill", skill, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(tmp_path / f"{name}.skill") as package:
        assert package.read(f"{name}/SKILL.md") == manifest.read_bytes()


@pytest.mark.parametrize(("filename", "diagnostic"), [
    ("SKILL.md", "Error creating SKILL.md"),
    ("example.py", "Error creating resource directories"),
])
def test_init_reports_write_errors_on_stderr(tmp_path, monkeypatch, capsys, filename, diagnostic):
    write_text = Path.write_text

    def simulate_write_error(path, *args, **kwargs):
        if path.name == filename:
            raise OSError("simulated write failure")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", simulate_write_error)
    init_skill = runpy.run_path(str(SKILL_CREATOR / "scripts" / "init_skill.py"))["init_skill"]
    assert init_skill("example-skill", tmp_path) is None
    out, err = capsys.readouterr()
    assert diagnostic in err
    assert diagnostic not in out


@pytest.mark.parametrize(
    "name",
    [
        "",
        "../sibling",
        "nested/child",
        r"nested\child",
        "Bad Name",
        "foo--bar",
        "-prefix",
        "suffix-",
        "x" * 41,
        pytest.param(None, id="absolute-path"),
    ],
)
def test_init_rejects_invalid_name_before_creating_directories(tmp_path, name):
    if name is None:
        name = str(tmp_path / "absolute-name")
    result = run_cli("init_skill", name, "--path", tmp_path / "skills", cwd=tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["con", "prn", "aux", "nul", "com1", "com9", "lpt1", "lpt9"])
def test_init_rejects_windows_device_names_before_creating_directories(tmp_path, name):
    root = tmp_path / "skills"
    result = run_cli("init_skill", name, "--path", root, cwd=tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"Skill name {name!r} is a reserved Windows device name" in result.stderr
    assert not root.exists()


def test_init_rejects_existing_directory_link(tmp_path):
    root = tmp_path / "skills"
    root.mkdir()
    target = tmp_path / "existing"
    target.mkdir()
    _symlink_or_skip(root / "my-skill", target, target_is_directory=True)
    result = run_cli("init_skill", "my-skill", "--path", root, cwd=tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not list(target.iterdir())


def test_package_includes_regular_files_and_skips_symbolic_links(tmp_path):
    # Existing skills may use names up to the validator's 64-character limit.
    name = "s" * 64
    skill = tmp_path / name
    assets = skill / "assets"
    assets.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Example skill.\n---\n", encoding="utf-8"
    )
    (assets / "example.txt").write_text("Example asset.\n", encoding="utf-8")
    (assets / "cached.pyc").touch()
    (skill / "evals").mkdir()
    (skill / "evals" / "fixture.json").touch()
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "sample.txt").write_text("Sample fixture.\n", encoding="utf-8")
    _symlink_or_skip(assets / "file-link", fixtures / "sample.txt")
    _symlink_or_skip(assets / "dir-link", fixtures, target_is_directory=True)
    _symlink_or_skip(assets / "internal-link", "example.txt")
    _symlink_or_skip(assets / "broken-link", "missing")

    # The default output can be the source directory, including on a repeat run.
    for _ in range(2):
        result = run_cli("package_skill", skill, cwd=skill)
        assert result.returncode == 0, result.stdout + result.stderr
        with zipfile.ZipFile(skill / f"{name}.skill") as package:
            assert set(package.namelist()) == {
                f"{name}/SKILL.md",
                f"{name}/assets/example.txt",
            }
            assert package.read(f"{name}/assets/example.txt") == b"Example asset.\n"


def test_package_requires_regular_manifest(tmp_path):
    skill = tmp_path / "example-skill"
    skill.mkdir()
    template = tmp_path / "template.md"
    template.write_text(
        "---\nname: example-skill\ndescription: Example skill.\n---\n", encoding="utf-8"
    )
    _symlink_or_skip(skill / "SKILL.md", template)
    output = tmp_path / "dist"
    result = run_cli("package_skill", skill, output, cwd=tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert not (output / "example-skill.skill").exists()


def test_package_rejects_output_file_link(tmp_path):
    skill = tmp_path / "example-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: example-skill\ndescription: Example skill.\n---\n", encoding="utf-8"
    )
    target = tmp_path / "sample.txt"
    target.write_bytes(b"Example fixture.")
    archive = tmp_path / "example-skill.skill"
    _symlink_or_skip(archive, target)
    result = run_cli("package_skill", skill, cwd=tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert archive.is_symlink()
    assert target.read_bytes() == b"Example fixture."
