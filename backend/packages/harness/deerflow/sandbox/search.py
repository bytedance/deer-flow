"""Local regex-backed grep matcher plus re-exports of pure-stdlib sandbox API search helpers."""

import errno as errno
import fnmatch as fnmatch
import os
import posixpath as posixpath
import re
import stat
import time
from collections.abc import Callable
from pathlib import Path
from pathlib import PurePosixPath as PurePosixPath

import regex

from deerflow.sandbox.exceptions import RegexSearchTimeoutError
from deerflow_sandbox_api.constants import VIRTUAL_PATH_PREFIX as VIRTUAL_PATH_PREFIX
from deerflow_sandbox_api.search import (
    _CONTENT_RULES as _CONTENT_RULES,
)
from deerflow_sandbox_api.search import (
    _GREP_RACE_ERRNOS as _GREP_RACE_ERRNOS,
)
from deerflow_sandbox_api.search import (
    _REPOSITORY_RULES as _REPOSITORY_RULES,
)
from deerflow_sandbox_api.search import (
    DEFAULT_LINE_SUMMARY_LENGTH as DEFAULT_LINE_SUMMARY_LENGTH,
)
from deerflow_sandbox_api.search import (
    DEFAULT_MAX_FILE_SIZE_BYTES as DEFAULT_MAX_FILE_SIZE_BYTES,
)
from deerflow_sandbox_api.search import (
    IGNORE_PATTERNS as IGNORE_PATTERNS,
)
from deerflow_sandbox_api.search import (
    REPO_IGNORE_PATTERNS as REPO_IGNORE_PATTERNS,
)
from deerflow_sandbox_api.search import (
    STAGING_PATTERNS as STAGING_PATTERNS,
)
from deerflow_sandbox_api.search import (
    USER_DATA_IGNORE_PATTERNS as USER_DATA_IGNORE_PATTERNS,
)
from deerflow_sandbox_api.search import (
    USER_DATA_PATTERNS as USER_DATA_PATTERNS,
)
from deerflow_sandbox_api.search import (
    GrepCoverage as GrepCoverage,
)
from deerflow_sandbox_api.search import (
    GrepMatch as GrepMatch,
)
from deerflow_sandbox_api.search import (
    IgnoreRules as IgnoreRules,
)
from deerflow_sandbox_api.search import (
    _compile_ignore_patterns as _compile_ignore_patterns,
)
from deerflow_sandbox_api.search import (
    _make_literal_matcher as _make_literal_matcher,
)
from deerflow_sandbox_api.search import (
    _match_segments as _match_segments,
)
from deerflow_sandbox_api.search import (
    _names_user_data as _names_user_data,
)
from deerflow_sandbox_api.search import (
    _rules_for_search as _rules_for_search,
)
from deerflow_sandbox_api.search import (
    find_glob_matches as find_glob_matches,
)
from deerflow_sandbox_api.search import (
    ignore_rules_for as ignore_rules_for,
)
from deerflow_sandbox_api.search import (
    is_binary_file as is_binary_file,
)
from deerflow_sandbox_api.search import (
    is_user_data_path as is_user_data_path,
)
from deerflow_sandbox_api.search import (
    normalize_sandbox_path as normalize_sandbox_path,
)
from deerflow_sandbox_api.search import (
    path_matches as path_matches,
)
from deerflow_sandbox_api.search import (
    search_uses_content_rules as search_uses_content_rules,
)
from deerflow_sandbox_api.search import (
    should_ignore_name as should_ignore_name,
)
from deerflow_sandbox_api.search import (
    should_ignore_path as should_ignore_path,
)
from deerflow_sandbox_api.search import (
    should_ignore_path_under_root as should_ignore_path_under_root,
)
from deerflow_sandbox_api.search import (
    truncate_line as truncate_line,
)
from deerflow_sandbox_api.search import (
    user_data_ignore_rules as user_data_ignore_rules,
)

# A model-supplied pattern such as ``(a|aa)+$`` backtracks exponentially, even on
# a short line. ``re`` cannot be stopped and holds the GIL while it matches, so
# such a search would stall every request in the process. Regex searches
# therefore match with the ``regex`` engine, which can stop at a timeout and
# releases the GIL. One search call gets this much matching time in total.
# The engines still differ on some Unicode details: ``\w`` in ``regex`` covers
# combining marks but not ``²`` or ``①``, which ``re`` counts as word characters.
REGEX_SEARCH_BUDGET_SECONDS = 10.0
_REPEAT_BRACE = re.compile(r"\{\d*(?:,\d*)?\}")
# ``(?flags)`` or ``(?flags-flags:``. Group 1 holds the flags turned on, group 2
# the flags turned off and group 3 says whether a scoped group starts.
_FLAG_GROUP = re.compile(r"\(\?([aiLmsux]*)(?:-([imsx]*))?([:)])")
# Under the verbose flag ``re`` skips only these; ``regex`` skips any Unicode space.
_RE_VERBOSE_SPACE = frozenset(" \t\n\r\v\f")


def _pin_re_literals(pattern: str) -> str:
    """Escape the ``{`` and ``[`` that ``re`` reads as literals.

    ``regex`` reads some of them as syntax that ``re`` does not have. For
    example, ``Error: {e}`` would become a fuzzy match and ``[[:space:]]`` a
    POSIX class. Escaping them keeps the match that ``re`` would give. The scan
    follows ``re``'s rules for escapes, sets, ``(?#...)`` comments and ``#``
    comments under the verbose flag, so a ``[`` that ``re`` ignores is not
    mistaken for the start of a set.

    Under the verbose flag, a Unicode space that ``re`` keeps as a literal is
    escaped, because ``regex`` would skip it.
    """
    out: list[str] = []
    index, length = 0, len(pattern)
    in_set = False
    verbose = [False]
    while index < length:
        char = pattern[index]
        if char == "\\":
            end = index + 2
            if pattern.startswith("N{", index + 1):
                close = pattern.find("}", index + 3)
                end = length if close < 0 else close + 1
            out.append(pattern[index:end])
            index = end
            continue
        if in_set:
            if char == "]":
                in_set = False
            out.append("\\[" if char == "[" else char)
            index += 1
            continue
        end = index + 1
        if char == "[":
            # A ``]`` right after ``[`` or ``[^`` is a member, not the end.
            if pattern.startswith("^", end):
                end += 1
            if pattern.startswith("]", end):
                end += 1
            in_set = True
        elif char == "(":
            flags = _FLAG_GROUP.match(pattern, index)
            if pattern.startswith("(?#", index):
                end = _skip_comment(pattern, index + 3, ")")
            elif flags is not None:
                end = flags.end()
                on = "x" in flags.group(1) or (verbose[-1] and "x" not in (flags.group(2) or ""))
                if flags.group(3) == ":":
                    verbose.append(on)
                else:
                    verbose[-1] = on
            else:
                if pattern.startswith("(?(", index):
                    # The condition of ``(?(name)yes|no)`` closes before the group does.
                    close = pattern.find(")", index + 3)
                    end = length if close < 0 else close + 1
                verbose.append(verbose[-1])
        elif char == ")":
            if len(verbose) > 1:
                verbose.pop()
        elif char == "#" and verbose[-1]:
            # ``regex`` would end the comment at an escaped newline, so its text is left out.
            index = _skip_comment(pattern, index + 1, "\n")
            out.append("#\n")
            continue
        elif verbose[-1] and char.isspace() and char not in _RE_VERBOSE_SPACE:
            out.append(f"\\u{ord(char):04x}")
            index += 1
            continue
        elif char == "{":
            brace = _REPEAT_BRACE.match(pattern, index)
            if brace is not None and brace.group() != "{}":
                end = brace.end()
            else:
                out.append("\\{")
                index += 1
                continue
        out.append(pattern[index:end])
        index = end
    return "".join(out)


def _skip_comment(pattern: str, index: int, terminator: str) -> int:
    """Return the index after the comment that runs from ``index``.

    Like ``re``, an escaped character never ends the comment.
    """
    length = len(pattern)
    while index < length:
        if pattern[index] == "\\":
            index += 2
        elif pattern[index] == terminator:
            return index + 1
        else:
            index += 1
    return length


def _make_regex_matcher(pattern: str, *, case_sensitive: bool) -> Callable[[str], bool]:
    # ``re`` still decides which patterns are valid, and its error reaches the caller.
    re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
    compiled = regex.compile(_pin_re_literals(pattern), regex.VERSION0 | (0 if case_sensitive else regex.IGNORECASE))
    remaining = REGEX_SEARCH_BUDGET_SECONDS

    def matches_line(line: str) -> bool:
        nonlocal remaining
        if remaining <= 0:
            raise _regex_budget_error()
        started = time.perf_counter()
        try:
            return compiled.search(line, timeout=remaining, concurrent=True) is not None
        except TimeoutError:
            # The builtin TimeoutError is an OSError, which the file loop
            # would treat as a read failure.
            raise _regex_budget_error() from None
        finally:
            remaining -= time.perf_counter() - started

    return matches_line


def _regex_budget_error() -> RegexSearchTimeoutError:
    return RegexSearchTimeoutError(
        f"Regex search stopped after {REGEX_SEARCH_BUDGET_SECONDS:g} seconds of matching. Nested or overlapping repetition such as (a|aa)+ can take exponential time. Simplify the pattern, narrow the path or glob, or set literal=true."
    )


def find_grep_matches(
    root: Path,
    pattern: str,
    *,
    glob_pattern: str | None = None,
    literal: bool = False,
    case_sensitive: bool = False,
    max_results: int = 100,
    max_file_size: int | None = None,
    line_summary_length: int = DEFAULT_LINE_SUMMARY_LENGTH,
    relative_prefix: str = "",
    user_data: bool = False,
    display_line: Callable[[str], str] | None = None,
    coverage: GrepCoverage | None = None,
) -> tuple[list[GrepMatch], bool]:
    """Search text files under ``root``.

    ``display_line`` rewrites a matched line for the caller before it is
    shortened to ``line_summary_length``; the pattern still matches the stored
    text. Rewriting after shortening could leave a cut-off fragment behind.
    """
    matches: list[GrepMatch] = []
    truncated = False
    root = root.resolve()

    if not root.exists():
        raise FileNotFoundError(root)
    root_is_file = root.is_file()
    if not root_is_file and not root.is_dir():
        raise NotADirectoryError(root)
    # The traversal budget keeps a directory walk bounded; a file the caller
    # named is read whatever its size, unless that caller sets its own budget.
    size_limit = DEFAULT_MAX_FILE_SIZE_BYTES if max_file_size is None else max_file_size

    if literal:
        matches_line = _make_literal_matcher(pattern, case_sensitive=case_sensitive)
    else:
        matches_line = _make_regex_matcher(pattern, case_sensitive=case_sensitive)

    # Only regex searches need the long-line work guard. Literal matching
    # avoids repeated-prefix rescans, including case-insensitive searches.
    _max_line_chars = line_summary_length * 10

    rules = ignore_rules_for(root, glob=glob_pattern, user_data=user_data)

    def handle_search_error(error: OSError) -> None:
        # Entries may disappear or change type during enumeration or reading.
        if error.errno not in _GREP_RACE_ERRNOS:
            raise error
        if coverage is not None:
            coverage.skipped_files = True

    def candidate_files():
        if root_is_file:
            yield root, root.name
            return

        for current_root, dirs, files in os.walk(root, onerror=handle_search_error):
            dirs[:] = [name for name in dirs if not rules.should_ignore(name)]
            rel_dir = Path(current_root).relative_to(root)
            for name in files:
                if rules.should_ignore(name):
                    continue
                yield Path(current_root) / name, (rel_dir / name).as_posix()

    for candidate_path, rel_path in candidate_files():
        if relative_prefix:
            rel_path = f"{relative_prefix}/{rel_path}"
        if glob_pattern is not None and not path_matches(glob_pattern, rel_path):
            continue

        try:
            if not root_is_file and candidate_path.is_symlink():
                if coverage is not None:
                    coverage.skipped_files = True
                continue
            file_path = candidate_path.resolve()
            if not root_is_file and not file_path.is_relative_to(root):
                continue
            file_stat = file_path.stat()
            if not stat.S_ISREG(file_stat.st_mode):
                continue
            if is_binary_file(file_path) or (file_stat.st_size > size_limit and (not root_is_file or max_file_size is not None)):
                if coverage is not None:
                    coverage.skipped_files = True
                continue
            # newline="\n" ends lines where LocalSandbox.read_file does, so a
            # hit's line_number is the start_line that reads it back; a bare
            # "\r" stays content. Like native grep on Unix, local matching
            # excludes LF. LocalSandbox also strips the CR in CRLF, so $ anchors
            # at the end of the line text for both line endings.
            with file_path.open(encoding="utf-8", errors="replace", newline="\n") as handle:
                line_number = 0
                for line_number, line in enumerate(handle, start=1):
                    if line.endswith("\r\n"):
                        line = line[:-2]
                    elif line.endswith("\n"):
                        line = line[:-1]
                    if len(line) > _max_line_chars:
                        if coverage is not None:
                            coverage.long_lines += 1
                        if not literal:
                            continue
                    if matches_line(line):
                        matches.append(
                            GrepMatch(
                                path=str(file_path),
                                line_number=line_number,
                                line=truncate_line(display_line(line) if display_line is not None else line, line_summary_length),
                            )
                        )
                        if len(matches) >= max_results:
                            truncated = True
                            return matches, truncated
                if coverage is not None:
                    coverage.files += 1
                    coverage.lines += line_number
        except OSError as exc:
            handle_search_error(exc)

    return matches, truncated
