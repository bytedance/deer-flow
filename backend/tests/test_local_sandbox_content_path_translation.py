"""Issue #7461 — only executable content gets container paths translated.

``write_file`` rewrites container paths inside the bytes it stores so a script
the agent wrote can run under a host interpreter (PR #1935). Applying that to
documents put host paths into deliverables, and ``read_file`` masked the
rewrite for agent-written files, so the agent read back the virtual path and
reported content it had not stored. Documents, data, and configs are now
stored verbatim; code files keep the translation.
"""

from __future__ import annotations

import builtins
import errno
import os
import runpy
import shutil
import threading
from pathlib import Path

import pytest

from deerflow.sandbox.local import local_sandbox as local_sandbox_module
from deerflow.sandbox.local.local_sandbox import LocalSandbox, PathMapping


def _sandbox(tmp_path: Path) -> LocalSandbox:
    outputs = tmp_path / "outputs"
    workspace = tmp_path / "workspace"
    outputs.mkdir()
    workspace.mkdir()
    return LocalSandbox(
        id="test",
        path_mappings=[
            PathMapping(container_path="/mnt/user-data/outputs", local_path=str(outputs)),
            PathMapping(container_path="/mnt/user-data/workspace", local_path=str(workspace)),
        ],
    )


@pytest.mark.parametrize(
    "name,content",
    [
        ("README.md", "# Run notes\nThe results table is saved at /mnt/user-data/outputs/results.csv\n"),
        ("notes.txt", "see /mnt/user-data/outputs/results.csv and /mnt/user-data/workspace/plot.png\n"),
        ("data.csv", "label,path\nrows,/mnt/user-data/outputs/results.csv\n"),
        ("settings.json", '{"output": "/mnt/user-data/outputs/results.csv"}\n'),
        ("export.yaml", "output: /mnt/user-data/outputs/results.csv\n"),
    ],
    ids=["markdown", "text", "csv", "json", "yaml"],
)
def test_non_executable_content_is_stored_verbatim(tmp_path, name, content):
    """A dictation of exact bytes must survive the write and the read-back."""
    sandbox = _sandbox(tmp_path)
    virtual = f"/mnt/user-data/outputs/{name}"

    sandbox.write_file(virtual, content)

    stored = (tmp_path / "outputs" / name).read_bytes().decode("utf-8")
    assert stored == content
    # read_file returns the stored bytes, so the agent cannot claim a rewrite it did not see.
    assert sandbox.read_file(virtual) == content


def test_extensionless_document_without_shebang_is_stored_verbatim(tmp_path):
    """``README`` with no suffix is a document, not a program (the shared rule's negative case)."""
    sandbox = _sandbox(tmp_path)
    content = "Install notes: /mnt/user-data/workspace/setup.sh\n"

    sandbox.write_file("/mnt/user-data/outputs/README", content)

    assert (tmp_path / "outputs" / "README").read_text(encoding="utf-8") == content


def test_append_keeps_document_paths_virtual(tmp_path):
    sandbox = _sandbox(tmp_path)
    sandbox.write_file("/mnt/user-data/outputs/README.md", "# Run notes\n")
    sandbox.write_file("/mnt/user-data/outputs/README.md", "saved at /mnt/user-data/outputs/results.csv\n", append=True)

    assert (tmp_path / "outputs" / "README.md").read_text(encoding="utf-8") == ("# Run notes\nsaved at /mnt/user-data/outputs/results.csv\n")


def test_append_to_shebang_script_still_translates_paths(tmp_path):
    """An extensionless script's interpreter line stays at the top of the file."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/collect"
    sandbox.write_file(virtual, "#!/bin/bash\nset -eu\n")
    sandbox.write_file(virtual, "cat /mnt/user-data/outputs/results.csv\n", append=True)

    stored = (tmp_path / "workspace" / "collect").read_text(encoding="utf-8")
    assert stored.startswith("#!/bin/bash\n")
    assert "/mnt/user-data" not in stored


@pytest.mark.parametrize(
    "name,content",
    [
        ("plot.py", 'OUTPUT = "/mnt/user-data/outputs/results.csv"\n'),
        ("run.sh", 'export PATH="/mnt/user-data/workspace/bin:/mnt/user-data/outputs/bin"\n'),
        ("run", "#!/bin/bash\ncat /mnt/user-data/outputs/results.csv\n"),
    ],
    ids=["python", "shell", "shebang-without-suffix"],
)
def test_executable_content_still_translates_paths(tmp_path, name, content):
    """PR #1935: a script must see host paths, or ``bash``/``python`` cannot open them."""
    sandbox = _sandbox(tmp_path)
    virtual = f"/mnt/user-data/workspace/{name}"

    sandbox.write_file(virtual, content)

    stored = (tmp_path / "workspace" / name).read_text(encoding="utf-8")
    assert "/mnt/user-data" not in stored
    assert Path(os.path.realpath(tmp_path)).as_posix() in stored
    # The reverse translation keeps the agent's view consistent with what it wrote.
    assert sandbox.read_file(virtual) == content


@pytest.mark.parametrize("directory", ["outputs", "outputs/sub"])
def test_script_preserves_trailing_slash_when_concatenating_filename(tmp_path, directory):
    sandbox = _sandbox(tmp_path)
    output_dir = tmp_path / directory
    output_dir.mkdir(exist_ok=True)
    virtual = "/mnt/user-data/workspace/main.py"
    content = f'from pathlib import Path\nout = "/mnt/user-data/{directory}/"\nPath(out + "report.txt").write_bytes(b"ok")\n'

    sandbox.write_file(virtual, content)
    runpy.run_path(str(tmp_path / "workspace" / "main.py"))

    assert (output_dir / "report.txt").read_bytes() == b"ok"
    assert not (tmp_path / f"{directory}report.txt").exists()
    assert sandbox.read_file(virtual) == content
    assert sandbox.download_file(virtual) == content.encode("utf-8")


@pytest.mark.parametrize("name", ["report.awk", "cleanup.sed", "plugin.lua", "plot.r", "run.tcl", "REPORT.AWK"])
def test_interpreter_script_suffixes_translate_container_paths(tmp_path, name):
    """``awk -f`` and friends open the script itself, so its container paths need host paths."""
    sandbox = _sandbox(tmp_path)
    content = 'BEGIN { while ((getline line < "/mnt/user-data/outputs/data.txt") > 0) print line }\n'
    virtual = f"/mnt/user-data/workspace/{name}"

    sandbox.write_file(virtual, content)

    stored = (tmp_path / "workspace" / name).read_text(encoding="utf-8")
    assert "/mnt/user-data" not in stored
    assert Path(os.path.realpath(tmp_path)).as_posix() in stored
    assert sandbox.read_file(virtual) == content


@pytest.mark.skipif(shutil.which("awk") is None, reason="awk is not installed")
def test_awk_script_written_through_the_sandbox_still_runs(tmp_path):
    """An AWK program that opens a container path must run through ``execute_command``."""
    sandbox = _sandbox(tmp_path)
    (tmp_path / "outputs" / "data.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    sandbox.write_file(
        "/mnt/user-data/workspace/report.awk",
        'BEGIN { while ((getline line < "/mnt/user-data/outputs/data.txt") > 0) print line }\n',
    )

    output = sandbox.execute_command("awk -f /mnt/user-data/workspace/report.awk /dev/null", timeout=20)

    assert "alpha" in output
    assert "beta" in output


def test_append_does_not_read_the_destination_before_classifying(tmp_path, monkeypatch):
    """A ``.py`` suffix already settles it, so the append must not open the file for reading."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/outputs/events.py"
    sandbox.write_file(virtual, "print('ready')\n")
    destination = os.path.realpath(tmp_path / "outputs" / "events.py")
    real_open = builtins.open

    def guard_reads(file, mode="r", *args, **kwargs):
        reads_only = not set(mode) & set("wa+")
        if isinstance(file, str) and reads_only and os.path.realpath(file) == destination:
            raise AssertionError("append opened the destination for reading")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guard_reads)

    sandbox.write_file(virtual, "print('appended')\n", append=True)

    assert (tmp_path / "outputs" / "events.py").read_text(encoding="utf-8") == "print('ready')\nprint('appended')\n"


def test_download_file_reverse_resolves_agent_written_script_like_read_file(tmp_path):
    """Issue #8259 — download_file mirrors read_file for agent-written scripts."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    content = "#!/bin/sh\ncat /mnt/user-data/outputs/data.csv\n"
    sandbox.write_file(virtual, content)

    # Pin the bug: write_file stores the host path so the script can run, and
    # read_file restores the virtual spelling while download_file used to leak it.
    stored = (tmp_path / "workspace" / "run.sh").read_text(encoding="utf-8")
    assert os.path.realpath(tmp_path).replace("\\", "/") in stored
    assert "/mnt/user-data" not in stored

    read_back = sandbox.read_file(virtual)
    downloaded = sandbox.download_file(virtual)

    assert read_back == content
    assert downloaded == content.encode("utf-8")
    assert os.path.realpath(tmp_path).encode() not in downloaded


def test_download_file_leaves_non_utf8_binary_at_agent_path_identical(tmp_path):
    """A binary replacement at a path ``write_file`` stored verbatim is untracked.

    An earlier revision of this fixture credited the UTF-8 decode guard here, but
    the replacement changed the recorded digest and returned at the revision
    check, never reaching the guard. With range fingerprints the guard is
    defensive only: a verified range holds exactly the UTF-8 bytes the sandbox
    stored, so this fixture pins the actual mechanism instead — verbatim writes
    are not tracked and the binary replacement passes through byte-identical.
    """
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/plot.png"
    sandbox.write_file(virtual, "placeholder\n")
    raw = b"\x89PNG\r\n\x1a\n" + os.path.realpath(tmp_path).encode("utf-8") + b"\x00\xff\xfe"
    (tmp_path / "workspace" / "plot.png").write_bytes(raw)

    assert sandbox.download_file(virtual) == raw


@pytest.mark.parametrize(
    "replacement_kind",
    ["text", "nul-containing-valid-utf8"],
    ids=["text", "nul-containing-valid-utf8"],
)
def test_agent_path_replaced_with_valid_utf8_is_returned_verbatim(tmp_path, replacement_kind):
    """A replacement at an agent-written path did not undergo translation (review P2)."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    sandbox.write_file(virtual, "#!/bin/sh\ncat /mnt/user-data/outputs/original.csv\n")
    target = tmp_path / "workspace" / "run.sh"
    stored = target.read_bytes()
    host = os.path.realpath(tmp_path).replace("\\", "/")
    if replacement_kind == "text":
        replacement = f"#!/bin/sh\ncat {host}/outputs/data.csv\n".encode()
    else:
        replacement = b"\x00\x01" + host.encode() + b"/outputs/data.csv\x00tail\n"
    target.write_bytes(replacement)
    assert stored != replacement

    # The current revision did not go through write_file's path translation, so
    # neither route rewrites the host path back to a virtual one.
    assert sandbox.read_file(virtual) == replacement.decode("utf-8")
    assert sandbox.download_file(virtual) == replacement


def test_agent_path_replaced_in_place_with_preserved_mtime_is_returned_verbatim(tmp_path):
    """A same-sized in-place rewrite that restores mtime is still a new revision."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    sandbox.write_file(virtual, "#!/bin/sh\ncat /mnt/user-data/outputs/data.csv\n")
    target = tmp_path / "workspace" / "run.sh"
    before = target.stat()
    replacement = target.read_bytes().replace(b"data.csv", b"DATA.csv")
    assert len(replacement) == before.st_size

    target.write_bytes(replacement)
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert target.stat().st_mtime_ns == before.st_mtime_ns

    # The bytes differ even though size and mtime still match the write_file output.
    assert sandbox.read_file(virtual) == replacement.decode("utf-8")
    assert sandbox.download_file(virtual) == replacement


def test_append_tracked_file_same_size_mtime_preserved_rewrite_is_verbatim(tmp_path):
    """A same-size in-place rewrite with preserved mtime fails the appended range's fingerprint.

    This is the case the old decode guard used to absorb: append-tracked
    revisions verified by stat identity alone could restore replacement bytes.
    The appended range's SHA-256 fingerprint rejects the rewrite instead.
    """
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    sandbox.write_file(virtual, "#!/bin/sh\n")
    sandbox.write_file(virtual, "cat /mnt/user-data/outputs/data.csv\n", append=True)
    target = tmp_path / "workspace" / "run.sh"
    before = target.stat()
    replacement = target.read_bytes().replace(b"data.csv", b"DATA.csv")
    assert len(replacement) == before.st_size

    target.write_bytes(replacement)
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert sandbox.read_file(virtual) == replacement.decode("utf-8")
    assert sandbox.download_file(virtual) == replacement


def test_read_file_slice_restores_on_the_read_descriptor_without_reopening(tmp_path, monkeypatch):
    """Review P2: a sliced read verifies the revision on its own descriptor.

    The pre-fix code re-opened the path to hash the whole file after reading the
    requested lines: an unbounded second read, and an atomic replacement made
    after the slice was read made the revision check observe a different file,
    leaking the host path. The slice must restore from the bytes it already read
    on the descriptor that produced them.
    """
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    content = "#!/bin/sh\ncat /mnt/user-data/outputs/data.csv\n"
    sandbox.write_file(virtual, content)
    target = tmp_path / "workspace" / "run.sh"
    host = os.path.realpath(tmp_path).replace("\\", "/")
    replacement = f"#!/bin/sh\ncat {host}/outputs/other.csv\n".encode()

    opens: list[str] = []
    real_opener = local_sandbox_module._open_regular_file

    def swapping_opener(path, flags):
        opens.append(path)
        if len(opens) == 2:
            # Atomic replacement between the slice read and the revision check:
            # the pre-fix code re-opened here and hashed the replacement.
            target.write_bytes(replacement)
        return real_opener(path, flags)

    monkeypatch.setattr(local_sandbox_module, "_open_regular_file", swapping_opener)

    # read_file slices rstrip each line, so a fully sliced file returns without
    # its trailing newline; the paths themselves must be restored either way.
    assert sandbox.read_file(virtual, start_line=1, end_line=2) == content[:-1]
    # The slice opened the file exactly once; no second open could observe the swap.
    assert opens == [os.path.realpath(str(target))]


def test_append_keeps_content_tracking_across_mtime_changes(tmp_path):
    """Review P2: an append keeps content verification; an mtime-only change must not disable it."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    first = "#!/bin/sh\ncat /mnt/user-data/outputs/data.csv\n"
    second = "echo /mnt/user-data/outputs/done.csv\n"
    sandbox.write_file(virtual, first)
    sandbox.write_file(virtual, second, append=True)
    target = tmp_path / "workspace" / "run.sh"
    before = target.stat()
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))

    # Changing only the mtime after the append keeps the recorded ranges intact:
    # both routes still restore the virtual paths of the whole file.
    assert sandbox.read_file(virtual) == first + second
    assert sandbox.download_file(virtual) == (first + second).encode("utf-8")


def test_append_restores_only_translated_range_preserving_binary_prefix(tmp_path):
    """Review P2: restoration covers only the appended translated range.

    A pre-existing UTF-8-decodable binary prefix holds a host path followed by
    a NUL. Whole-file restoration rewrote that prefix and could lstat a path
    with an embedded NUL; the base downloaded those bytes intact.
    """
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    host = os.path.realpath(tmp_path).replace("\\", "/")
    # A UTF-8-decodable binary prefix: a check mark and quote open the path
    # (a word character would block the match), and a NUL sits inside the path
    # tail, so whole-file restoration raises
    # ``ValueError: lstat: embedded null character in path``.
    prefix = b"\xe2\x9c\x93\x22" + host.encode("utf-8") + b"/outputs/sub\x00\xe2\x9c\x93"
    target = tmp_path / "workspace" / "run.sh"
    target.write_bytes(prefix)
    appended = "echo /mnt/user-data/outputs/data.csv\n"

    sandbox.write_file(virtual, appended, append=True)

    data = sandbox.download_file(virtual)
    assert data[: len(prefix)] == prefix
    assert data[len(prefix) :] == appended.encode("utf-8")


def test_verbatim_document_download_keeps_literal_host_paths(tmp_path):
    """Review P2: verbatim writes are not tracked, so literal paths survive the download."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/outputs/manifest.json"
    host = os.path.realpath(tmp_path).replace("\\", "/")
    content = f'{{"log": "{host}/outputs/results.csv"}}\n'

    sandbox.write_file(virtual, content)

    assert sandbox.download_file(virtual) == content.encode("utf-8")
    assert sandbox.read_file(virtual) == content


def test_download_file_efbig_applies_to_on_disk_size_before_restoration(tmp_path):
    """Review suggestion: the ceiling is enforced on the on-disk size before restoration.

    Here the host spelling is longer than the virtual one, so restoration
    shrinks the payload below the caller's ceiling; the download still refuses
    because the on-disk size already exceeds it.
    """
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    content = "#!/bin/sh\ncat /mnt/user-data/workspace/data.csv\n"
    sandbox.write_file(virtual, content)

    stored = (tmp_path / "workspace" / "run.sh").read_bytes()
    restored = sandbox.read_file(virtual).encode("utf-8")
    assert len(restored) < len(stored)

    with pytest.raises(OSError) as raised:
        sandbox.download_file(virtual, max_bytes=len(restored))
    assert raised.value.errno == errno.EFBIG

    # With a ceiling that covers the on-disk size, the shrinking restoration returns normally.
    assert sandbox.download_file(virtual, max_bytes=len(stored)) == restored


def test_agent_written_script_mode_change_still_restores_paths(tmp_path):
    """A metadata-only change keeps the content revision and stays restorable."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    content = "#!/bin/sh\ncat /mnt/user-data/outputs/data.csv\n"
    sandbox.write_file(virtual, content)
    target = tmp_path / "workspace" / "run.sh"

    target.chmod(0o755)

    assert sandbox.read_file(virtual) == content
    assert sandbox.download_file(virtual) == content.encode()


def test_download_file_does_not_reverse_resolve_non_agent_file(tmp_path):
    """User uploads and external output keep their bytes, matching read_file."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/outputs/config.yml"
    raw = f"output_dir: {os.path.realpath(tmp_path)}/outputs\n".encode()
    (tmp_path / "outputs" / "config.yml").write_bytes(raw)

    assert sandbox.download_file(virtual) == raw


def test_download_file_keeps_max_bytes_and_efbig_semantics(tmp_path):
    """The existing byte ceiling still accepts an exact fit and rejects one over."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/outputs/report.txt"
    sandbox.write_file(virtual, "x" * 16)

    assert sandbox.download_file(virtual, max_bytes=16) == b"x" * 16
    with pytest.raises(OSError) as raised:
        sandbox.download_file(virtual, max_bytes=15)
    assert raised.value.errno == errno.EFBIG
    assert raised.value.filename == virtual


def test_download_file_max_bytes_applies_to_restored_bytes(tmp_path):
    """A longer virtual prefix can expand the payload past the caller's ceiling."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    virtual_prefix = "/mnt/user-data/" + "very-long-virtual-prefix" * 8
    sandbox = LocalSandbox(
        "test",
        path_mappings=[PathMapping(container_path=virtual_prefix, local_path=str(workspace))],
    )
    virtual = f"{virtual_prefix}/run.sh"
    sandbox.write_file(virtual, f"#!/bin/sh\ncat {virtual_prefix}/data.csv\n")

    stored_size = (workspace / "run.sh").stat().st_size
    restored_content = sandbox.read_file(virtual).encode("utf-8")
    assert len(restored_content) > stored_size
    assert sandbox.download_file(virtual, max_bytes=len(restored_content)) == restored_content

    with pytest.raises(OSError) as raised:
        sandbox.download_file(virtual, max_bytes=stored_size)
    assert raised.value.errno == errno.EFBIG


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are a POSIX primitive")
@pytest.mark.parametrize("name", ["events.py", "events"], ids=["suffix-settles-the-answer", "extensionless-shebang-sniff"])
def test_append_to_a_named_pipe_does_not_block_while_classifying(tmp_path, name):
    """Classification must not wait on the destination, whichever shape settles it.

    A ``.py`` suffix settles the answer with no I/O; an extensionless name
    reaches the shebang sniff, which has to open the destination without
    waiting and reject the non-regular handle before reading. Reading a FIFO
    waits for the other end and for data; the append used to complete as soon
    as a reader was connected.
    """
    sandbox = _sandbox(tmp_path)
    fifo = tmp_path / "outputs" / name
    os.mkfifo(fifo)
    virtual = f"/mnt/user-data/outputs/{name}"
    received: list[str] = []

    def read_pipe() -> None:
        with open(fifo, encoding="utf-8") as reader:
            received.append(reader.read())

    reader_thread = threading.Thread(target=read_pipe, daemon=True)
    reader_thread.start()

    errors: list[BaseException] = []

    def append_pipe() -> None:
        try:
            sandbox.write_file(virtual, "ready\n", append=True)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)

    writer_thread = threading.Thread(target=append_pipe, daemon=True)
    writer_thread.start()
    writer_thread.join(5)

    assert not writer_thread.is_alive(), "append blocked while classifying the destination"
    assert errors == []
    reader_thread.join(5)
    assert received == ["ready\n"]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_read_file_partial_slice_restores_virtual_paths(tmp_path, newline):
    """A partial line slice must restore virtual paths without leaking host paths."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    host = os.path.realpath(tmp_path).replace("\\", "/")
    content = newline.join(
        [
            "#!/bin/sh",
            "cat /mnt/user-data/outputs/data.csv",
            "echo /mnt/user-data/workspace/done.txt",
            "",
        ]
    )
    sandbox.write_file(virtual, content)

    stored = (tmp_path / "workspace" / "run.sh").read_text(encoding="utf-8")
    assert host in stored

    prefix_slice = sandbox.read_file(virtual, start_line=1, end_line=2)
    assert prefix_slice == "#!/bin/sh\ncat /mnt/user-data/outputs/data.csv"
    assert host not in prefix_slice

    middle_slice = sandbox.read_file(virtual, start_line=2, end_line=2)
    assert middle_slice == "cat /mnt/user-data/outputs/data.csv"
    assert host not in middle_slice


def test_read_file_partial_slice_restores_paths_across_unterminated_append(tmp_path):
    """An append completing a line must still restore on a partial slice before EOF."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    host = os.path.realpath(tmp_path).replace("\\", "/")
    sandbox.write_file(virtual, "#!/bin/sh\ncp /mnt/user-data/outputs/in.csv")
    sandbox.write_file(virtual, " /mnt/user-data/workspace/out.csv\necho /mnt/user-data/workspace/tail.txt\n", append=True)

    partial = sandbox.read_file(virtual, start_line=1, end_line=2)
    assert partial == "#!/bin/sh\ncp /mnt/user-data/outputs/in.csv /mnt/user-data/workspace/out.csv"
    assert host not in partial


def test_write_file_tracks_only_translated_lines_in_sparse_scripts(tmp_path):
    """Untranslated and blank lines must not retain per-line range metadata."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/sparse.sh"
    resolved = sandbox._resolve_path(virtual)
    host = os.path.realpath(tmp_path).replace("\\", "/")

    sandbox.write_file(virtual, "\n" * 80_000)
    assert resolved not in sandbox._agent_written_paths

    sandbox.write_file(virtual, "cat /mnt/user-data/outputs/data.csv\n" + "\n" * 79_900)
    recorded = sandbox._agent_written_paths[resolved]
    assert len(recorded.ranges) == 1
    first_line = sandbox.read_file(virtual, start_line=1, end_line=1)
    assert first_line == "cat /mnt/user-data/outputs/data.csv"
    assert host not in first_line

    # Appending untranslated lines to the same inode keeps the existing single range.
    sandbox.write_file(virtual, "echo done\n", append=True)
    assert len(sandbox._agent_written_paths[resolved].ranges) == 1
    assert sandbox.read_file(virtual, start_line=1, end_line=1) == "cat /mnt/user-data/outputs/data.csv"

    # Overwriting with untranslated content drops stale tracking state.
    sandbox.write_file(virtual, "echo plain\n")
    assert resolved not in sandbox._agent_written_paths


@pytest.mark.parametrize(
    ("appended", "expect_restored_tail"),
    [
        ("echo after\n", False),
        ("cat /mnt/user-data/outputs/appended.csv\n", True),
    ],
    ids=["untranslated-append", "translated-append"],
)
def test_append_after_atomic_replacement_does_not_inherit_previous_ranges(tmp_path, appended, expect_restored_tail):
    """Appending after an atomic file replacement must not carry old fingerprints onto the new inode."""
    sandbox = _sandbox(tmp_path)
    virtual = "/mnt/user-data/workspace/run.sh"
    host = os.path.realpath(tmp_path).replace("\\", "/")
    sandbox.write_file(virtual, "#!/bin/sh\ncat /mnt/user-data/outputs/data.csv\necho ok\n")

    target = tmp_path / "workspace" / "run.sh"
    original_bytes = target.read_bytes()
    # Replace only line 1 with the same byte length so line 2 stays at the exact
    # same byte offset and SHA-256 digest on a fresh inode.
    replacement = original_bytes.replace(b"#!/bin/sh\n", b"#!/bin/zz\n", 1)
    assert len(replacement) == len(original_bytes)
    tmp_replacement = tmp_path / "workspace" / ".run.sh.replacement"
    tmp_replacement.write_bytes(replacement)
    os.replace(tmp_replacement, target)

    # Before append, the replacement downloads and reads byte-for-byte.
    assert sandbox.download_file(virtual) == replacement
    assert sandbox.read_file(virtual) == replacement.decode("utf-8")

    sandbox.write_file(virtual, appended, append=True)

    expected = replacement.decode("utf-8") + appended
    assert sandbox.read_file(virtual) == expected
    assert sandbox.download_file(virtual) == expected.encode("utf-8")
    assert f"cat {host}/outputs/data.csv" in sandbox.read_file(virtual)
    if expect_restored_tail:
        assert "/mnt/user-data/outputs/appended.csv" in sandbox.read_file(virtual)
