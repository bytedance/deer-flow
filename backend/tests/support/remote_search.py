"""Real-shell regression cases for remote grep and glob (#5376)."""

import os
import shutil

import pytest

requires_search_tools = pytest.mark.skipif(
    os.name == "nt" or any(shutil.which(tool) is None for tool in ("sh", "head", "grep", "find")),
    reason="POSIX sh, head, grep and find required",
)


def remote_search_env(tmp_path, failing: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    if failing is not None:
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        fake = bin_dir / failing
        fake.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
        fake.chmod(0o755)
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    return env


def run_search(box, op: str, root: str):
    return box.grep(root, "needle") if op == "grep" else box.glob(root, "**/*.py")


@requires_search_tools
class RemoteSearchContract:
    """Each provider supplies its own SDK adapter via make_sandbox."""

    @pytest.mark.parametrize("op", ["grep", "glob"])
    def test_remote_search_missing_root_raises_file_not_found(self, tmp_path, monkeypatch, op) -> None:
        with pytest.raises(FileNotFoundError):
            run_search(self.make_sandbox(tmp_path, monkeypatch), op, str(tmp_path / "missing"))

    @pytest.mark.parametrize(("op", "binary"), [("grep", "grep"), ("glob", "find")])
    def test_remote_search_missing_binary_raises_instead_of_no_matches(self, tmp_path, monkeypatch, op, binary) -> None:
        with pytest.raises(OSError, match="exited with code 127"):
            run_search(self.make_sandbox(tmp_path, monkeypatch, failing=binary), op, str(tmp_path))

    def test_remote_search_keeps_real_matches_and_genuine_no_match(self, tmp_path, monkeypatch) -> None:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.py").write_text("def needle():\n", encoding="utf-8")
        box = self.make_sandbox(tmp_path, monkeypatch)

        matches, _ = box.grep(str(tmp_path), "needle")
        assert [(os.path.basename(m.path), m.line_number) for m in matches] == [("app.py", 1)]
        assert box.grep(str(tmp_path), "zzz_nothing") == ([], False)
        found, _ = box.glob(str(tmp_path), "**/*.py")
        assert [os.path.basename(path) for path in found] == ["app.py"]
        assert box.glob(str(tmp_path), "*.md") == ([], False)

    @pytest.mark.parametrize(("op", "entries", "truncated"), [("grep", 51, False), ("grep", 52, True), ("glob", 51, False), ("glob", 52, True)])
    def test_remote_search_reports_truncation_when_the_cap_hides_filtered_results(self, tmp_path, monkeypatch, op, entries, truncated) -> None:
        # max_results=1 caps the raw stream at 51 lines, and every line falls outside
        # the glob, so nothing survives the Python-side filter. Only the cap decides
        # whether that empty result is complete; reporting it as such reads as "no
        # matches" while an in-scope file may sit past the cap.
        (tmp_path / "other").mkdir()
        for index in range(entries):
            (tmp_path / "other" / f"f{index}.js").write_text("needle\n", encoding="utf-8")
        box = self.make_sandbox(tmp_path, monkeypatch)

        if op == "grep":
            result = box.grep(str(tmp_path), "needle", glob="src/*.js", max_results=1)
        else:
            result = box.glob(str(tmp_path), "src/*.js", max_results=1)

        assert result == ([], truncated)

    @pytest.mark.parametrize(("op", "entries", "truncated"), [("grep", 1, False), ("grep", 2, True), ("glob", 1, False), ("glob", 2, True)])
    def test_remote_search_exactly_full_is_not_truncated(self, tmp_path, monkeypatch, op, entries, truncated) -> None:
        # max_results=1 over a tree holding one in-scope match is a complete result:
        # the Python-side loop used to return on the max-th match without looking for
        # one more, so an exhausted search over a one-match tree read as cut off. A
        # second match keeps that report honest.
        (tmp_path / "src").mkdir()
        for index in range(entries):
            (tmp_path / "src" / f"f{index}.js").write_text("needle\n", encoding="utf-8")
        box = self.make_sandbox(tmp_path, monkeypatch)

        if op == "grep":
            matches, reported = box.grep(str(tmp_path), "needle", glob="src/*.js", max_results=1)
        else:
            matches, reported = box.glob(str(tmp_path), "src/*.js", max_results=1)

        assert len(matches) == 1
        assert reported is truncated
