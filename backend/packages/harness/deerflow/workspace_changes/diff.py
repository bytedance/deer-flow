from __future__ import annotations

import difflib

from .types import (
    DiffUnavailableReason,
    FileSnapshot,
    WorkspaceChangeLimits,
    WorkspaceChangeResult,
    WorkspaceChangeStatus,
    WorkspaceChangeSummary,
    WorkspaceFileChange,
    WorkspaceSnapshot,
)


def compare_snapshots(
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    *,
    limits: WorkspaceChangeLimits | None = None,
) -> WorkspaceChangeResult:
    resolved_limits = limits or WorkspaceChangeLimits()
    changes: list[WorkspaceFileChange] = []
    created = modified = deleted = symlink_created = additions = deletions = 0
    total_diff_bytes = 0
    truncated = before.truncated or after.truncated

    for path in sorted(get_changed_paths(before, after)):
        before_file = before.files.get(path)
        after_file = after.files.get(path)

        status = _status(before_file, after_file)
        if status == "created":
            created += 1
        elif status == "modified":
            modified += 1
        elif status == "symlink_created":
            symlink_created += 1
        else:
            deleted += 1

        diff, line_additions, line_deletions, diff_truncated, reason = _build_diff(
            path,
            before_file,
            after_file,
            remaining_bytes=max(0, resolved_limits.max_total_diff_bytes - total_diff_bytes),
        )
        if diff:
            total_diff_bytes += len(diff.encode("utf-8"))
        if diff_truncated or reason in {"large", "truncated"}:
            truncated = True
        additions += line_additions
        deletions += line_deletions

        if len(changes) < resolved_limits.max_files:
            sample = after_file or before_file
            assert sample is not None
            changes.append(
                WorkspaceFileChange(
                    path=path,
                    root=sample.root,
                    status=status,
                    binary=bool((after_file or before_file).binary if (after_file or before_file) else False),
                    sensitive=bool((after_file or before_file).sensitive if (after_file or before_file) else False),
                    size_before=before_file.size if before_file else None,
                    size_after=after_file.size if after_file else None,
                    sha256_before=before_file.sha256 if before_file else None,
                    sha256_after=after_file.sha256 if after_file else None,
                    diff=diff,
                    diff_truncated=diff_truncated,
                    diff_unavailable_reason=reason,
                    additions=line_additions,
                    deletions=line_deletions,
                    symlink=bool((after_file or before_file).symlink if (after_file or before_file) else False),
                    symlink_target_before=before_file.symlink_target if before_file else None,
                    symlink_target_after=after_file.symlink_target if after_file else None,
                )
            )
        else:
            truncated = True

    return WorkspaceChangeResult(
        summary=WorkspaceChangeSummary(
            created=created,
            modified=modified,
            deleted=deleted,
            symlink_created=symlink_created,
            additions=additions,
            deletions=deletions,
            truncated=truncated,
        ),
        files=changes,
        limits=resolved_limits,
    )


def get_changed_paths(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> set[str]:
    changed: set[str] = set()
    for path in set(before.files) | set(after.files):
        before_file = before.files.get(path)
        after_file = after.files.get(path)
        # Absence from a partial scan does not prove creation or deletion.
        if (before_file is None and before.truncated) or (after_file is None and after.truncated):
            continue
        if before_file and after_file and _same_file(before_file, after_file):
            continue
        changed.add(path)
    return changed


#: Virtual prefix of the outputs workspace root. Shared with ``recorder.py`` so
#: the delivery filter below cannot silently drift from the scanner's paths.
OUTPUTS_VIRTUAL_PREFIX = "/mnt/user-data/outputs"


def _is_hidden_output_path(path: str) -> bool:
    """Whether any segment below the outputs root starts with a dot.

    Scheduled tasks and agents keep working state under outputs (a cursor or
    state JSON, a ``.work/`` scratch tree). Those files are not deliverables, so
    they must not make an otherwise finished run fail delivery verification.
    """
    prefix = f"{OUTPUTS_VIRTUAL_PREFIX}/"
    if not path.startswith(prefix):
        return False
    return any(segment.startswith(".") for segment in path[len(prefix) :].split("/") if segment)


def get_changed_output_paths(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> list[str]:
    """Return regular output changes established by the bounded snapshots.

    Paths absent from a truncated before snapshot are omitted, including
    genuinely new files; modifications observed in both snapshots are retained.
    Hidden paths are working state, not deliverables. The worker's delivery
    check relies on this list and is skipped when it is empty, so an empty
    result does not prove that the run produced no outputs.
    """
    paths: list[str] = []
    for path in sorted(get_changed_paths(before, after)):
        snapshot = after.files.get(path)
        if snapshot is not None and snapshot.root == "outputs" and not snapshot.symlink and not _is_hidden_output_path(path):
            paths.append(path)
    return paths


def _status(
    before_file: FileSnapshot | None,
    after_file: FileSnapshot | None,
) -> WorkspaceChangeStatus:
    # A symlink now occupying a path that was not already a symlink is always
    # surfaced distinctly - whether it is brand new (before_file is None) or it
    # just replaced a regular file (before_file is None => "deleted" would
    # otherwise be reported even though the path is still alive on disk, just
    # as a symlink that may point anywhere on the host).
    before_was_symlink = before_file is not None and before_file.symlink
    after_is_symlink = after_file is not None and after_file.symlink
    if after_is_symlink and not before_was_symlink:
        return "symlink_created"
    if before_file is None:
        return "created"
    if after_file is None:
        return "deleted"
    return "modified"


def _same_file(before_file: FileSnapshot, after_file: FileSnapshot) -> bool:
    # Symlink snapshots never populate sha256, and a retargeted link (or a
    # regular-file/symlink swap) can keep the same size and mtime, so link
    # status and target must be compared before the size/mtime fallback
    # (#8550). A symlink's content is its target: same target = unchanged.
    # When neither side has a recorded target, compare metadata so a recreated
    # link with different size or mtime is still detected.
    if before_file.symlink or after_file.symlink:
        if before_file.symlink != after_file.symlink:
            return False
        if before_file.symlink_target is not None or after_file.symlink_target is not None:
            return before_file.symlink_target == after_file.symlink_target
        return before_file.size == after_file.size and before_file.mtime_ns == after_file.mtime_ns
    if before_file.sha256 is not None and after_file.sha256 is not None:
        return before_file.sha256 == after_file.sha256
    return before_file.size == after_file.size and before_file.mtime_ns == after_file.mtime_ns


def _split_diff_lines(text: str) -> list[str]:
    """Split *text* into unified-diff lines, each keeping its own line ending.

    Only LF ends a line in a text file: a form feed, U+2028, NEL and the other
    characters ``str.splitlines()`` also breaks on are ordinary content, and
    splitting there reports lines the file does not have — the hunk header,
    its counts and its content then describe a different file than the one on
    disk. Keeping the terminator on every line makes an edit that only touches
    one (CRLF vs LF, a removed or added final newline) a visible change instead
    of an empty diff. The last line stays unterminated when the text has no
    final LF so :func:`_render_diff` can flag it the way diff(1) does.
    """
    if not text:
        return []
    parts = text.split("\n")
    lines = [f"{part}\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _render_diff(lines: list[str]) -> str:
    """Join diff lines, marking a hunk line that has no trailing newline.

    difflib yields a body line without its terminator when the file's last
    line has none; appending the marker keeps the next line from being glued
    onto it and preserves the git/diff(1) convention.

    Like the legacy ``"\\n".join(lines)``, the rendered diff has no trailing
    newline: consumers render it with ``diff.split("\\n")``, so a trailing one
    would add a blank row, and LF-only edits must stay byte-identical.
    """
    rendered: list[str] = []
    for line in lines:
        if line.endswith("\n"):
            rendered.append(line)
            continue
        rendered.append(f"{line}\n")
        rendered.append("\\ No newline at end of file\n")
    return "".join(rendered).removesuffix("\n")


def _build_diff(
    path: str,
    before_file: FileSnapshot | None,
    after_file: FileSnapshot | None,
    *,
    remaining_bytes: int,
) -> tuple[str, int, int, bool, DiffUnavailableReason | None]:
    reason = _diff_unavailable_reason(before_file, after_file)
    if reason is not None:
        return "", 0, 0, False, reason

    before_text = _snapshot_text(before_file) if before_file else ""
    after_text = _snapshot_text(after_file) if after_file else ""

    if before_file is not None and before_text is None:
        return "", 0, 0, False, None
    if after_file is not None and after_text is None:
        return "", 0, 0, False, None

    lines = list(
        difflib.unified_diff(
            _split_diff_lines(before_text),
            _split_diff_lines(after_text),
            fromfile=f"a{path}",
            tofile=f"b{path}",
            lineterm="\n",
        )
    )
    diff = _render_diff(lines)
    additions, deletions = _count_diff_lines(lines)
    if len(diff.encode("utf-8")) > remaining_bytes:
        return "", additions, deletions, True, "truncated"
    return diff, additions, deletions, False, None


def _diff_unavailable_reason(
    before_file: FileSnapshot | None,
    after_file: FileSnapshot | None,
) -> DiffUnavailableReason | None:
    files = [file for file in (before_file, after_file) if file is not None]
    for preferred in ("symlink", "sensitive", "binary", "large"):
        if any(file.content_unavailable_reason == preferred for file in files):
            return preferred  # type: ignore[return-value]
    return None


def _snapshot_text(file: FileSnapshot | None) -> str | None:
    if file is None:
        return ""
    if file.text is not None:
        return file.text
    if file.text_path:
        try:
            # The cache is published byte-exactly (the scanner pins
            # newline="\n"), so read it back without newline translation:
            # universal newlines would silently rewrite a decoded CRLF
            # snapshot into LF text and corrupt the served content.
            with open(file.text_path, encoding="utf-8", newline="") as cached:
                return cached.read()
        except OSError:
            return None
    return None


def _count_diff_lines(lines: list[str]) -> tuple[int, int]:
    additions = 0
    deletions = 0
    # difflib.unified_diff always emits the two file headers ("--- a/…" then
    # "+++ b/…") first; skip them by position. A prefix test can't tell them
    # apart from a hunk-body line whose content starts with "-- "/"++ " (e.g. a
    # deleted SQL comment "-- get users" becomes the diff line "--- get users"),
    # which would then be dropped from the count.
    for line in lines[2:]:
        if line.startswith("+"):
            additions += 1
        elif line.startswith("-"):
            deletions += 1
    return additions, deletions
