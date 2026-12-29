import errno
import fnmatch
import os
import posixpath
import re
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import regex

from deerflow.config.paths import VIRTUAL_PATH_PREFIX
from deerflow.sandbox.exceptions import RegexSearchTimeoutError

# Repository noise: version-control metadata, dependency trees, build output
# and editor scratch. These names are machinery, never user content.
REPO_IGNORE_PATTERNS = [
    ".git",
    ".svn",
    ".hg",
    ".bzr",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".env",
    "env",
    ".tox",
    ".nox",
    ".eggs",
    "*.egg-info",
    "site-packages",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".output",
    ".turbo",
    "target",
    "out",
    ".idea",
    ".vscode",
    "*.swp",
    "*.swo",
    "*~",
    ".project",
    ".classpath",
    ".settings",
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
    "*.lnk",
    ".coverage",
    "coverage",
    ".nyc_output",
    "htmlcov",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
]

# Data-looking names that are ordinary user files. Uploads arrive as ``*.log``
# and ``logs/`` is a directory the user made, so outside a git checkout these
# stay searchable; inside one they are the repository noise the list is for.
# ``.upload-*.part`` is the in-flight upload suffix and stays ignored everywhere.
USER_DATA_PATTERNS = ["*.log", "*.tmp", "*.temp", "*.bak", "*.cache", ".cache", "logs"]

# In-flight uploads are repository machinery, not content: they stay hidden in
# user data too, until publication renames them.
STAGING_PATTERNS = [".upload-*.part"]

# ``should_ignore_name`` keeps answering with the repository defaults.
IGNORE_PATTERNS = [*REPO_IGNORE_PATTERNS, *USER_DATA_PATTERNS, *STAGING_PATTERNS]

# Directory walks skip files above this so one huge log cannot stall a search;
# a file named as the search root is read whatever its size.
DEFAULT_MAX_FILE_SIZE_BYTES = 1_000_000
DEFAULT_LINE_SUMMARY_LENGTH = 200
_GREP_RACE_ERRNOS = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR, getattr(errno, "ESTALE", errno.ENOENT)}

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


@dataclass(frozen=True)
class GrepMatch:
    path: str
    line_number: int
    line: str


@dataclass
class GrepCoverage:
    """One local scan, including all mounts searched by the same call."""

    files: int = 0
    lines: int = 0
    long_lines: int = 0
    skipped_files: bool = False


# ``should_ignore_name`` runs once per directory entry during glob/grep tree
# walks, so we avoid ~50 ``fnmatch`` calls per name. Most ignore patterns are
# literal names (O(1) set lookup after normcase); the few glob patterns are
# pre-translated into a single combined regex. ``os.path.normcase`` keeps the
# same case behavior ``fnmatch`` applies (case-sensitive on POSIX, folded on
# Windows).
def _compile_ignore_patterns(patterns: list[str]) -> tuple[frozenset[str], re.Pattern[str] | None]:
    exact = frozenset(os.path.normcase(p) for p in patterns if not any(c in p for c in "*?["))
    globs = [p for p in patterns if any(c in p for c in "*?[")]
    combined = re.compile("|".join(fnmatch.translate(os.path.normcase(p)) for p in globs)) if globs else None
    return exact, combined


@dataclass(frozen=True)
class IgnoreRules:
    """Name filter for one search root."""

    exact: frozenset[str]
    glob_re: re.Pattern[str] | None

    def should_ignore(self, name: str) -> bool:
        normalized = os.path.normcase(name)
        if normalized in self.exact:
            return True
        return self.glob_re is not None and self.glob_re.match(normalized) is not None


_REPOSITORY_RULES = IgnoreRules(*_compile_ignore_patterns(IGNORE_PATTERNS))
# User-data roots keep hiding repository machinery and in-flight uploads; only
# the data-looking names become content. The remote ``ls`` prune list prunes
# exactly these names, so it must stay in sync with ``_CONTENT_RULES``.
USER_DATA_IGNORE_PATTERNS = [*REPO_IGNORE_PATTERNS, *STAGING_PATTERNS]
_CONTENT_RULES = IgnoreRules(*_compile_ignore_patterns(USER_DATA_IGNORE_PATTERNS))


def should_ignore_name(name: str) -> bool:
    """What a search inside a git checkout hides: the repository defaults."""
    return _REPOSITORY_RULES.should_ignore(name)


def _names_user_data(pattern: str) -> bool:
    return any(fnmatch.fnmatchcase(part, candidate) for part in pattern.split("/") for candidate in USER_DATA_PATTERNS)


def search_uses_content_rules(*, glob: str | None, user_data: bool) -> bool:
    """Whether a search treats data-looking names (``*.log``, ``logs/``) as content.

    A ``user_data`` root always does; so does an explicit glob that names user
    data, because asking for ``*.log`` is a request for logs even in a checkout.
    The in-sandbox ``find`` prune list must make the same choice, or the walk
    would prune away a name the caller asked for.
    """
    return user_data or (glob is not None and _names_user_data(glob))


def _rules_for_search(*, glob: str | None, user_data: bool) -> IgnoreRules:
    """The one place the user-data / explicit-glob rule split is decided."""
    if search_uses_content_rules(glob=glob, user_data=user_data):
        return _CONTENT_RULES
    return _REPOSITORY_RULES


def ignore_rules_for(search_root: Path, *, glob: str | None = None, user_data: bool = False) -> IgnoreRules:
    """Names to skip while searching ``search_root``.

    Everything except the user's own files keeps the repository filter, so a
    skills mount or an ad-hoc host path hides ``*.log`` as it always did.
    ``user_data`` marks a root the sandbox maps to ``/mnt/user-data``; there
    ``*.log`` and ``logs/`` are content, so only repository noise is hidden. A
    glob the caller spelled out wins over the defaults: asking for ``*.log`` is
    a request for logs, even in a checkout.
    """
    return _rules_for_search(glob=glob, user_data=user_data)


def normalize_sandbox_path(path: str) -> str:
    """Collapse redundant separators and ``.`` segments in a POSIX sandbox path.

    Remote tools pass the caller's path through, so ``/mnt//user-data`` and
    ``/mnt/./user-data`` address the same tree as ``/mnt/user-data`` and must
    receive the same ignore rules.
    """
    normalized = posixpath.normpath(path.replace("\\", "/"))
    if normalized.startswith("//"):
        # POSIX reserves a leading ``//``; the sandboxes treat it as ``/``.
        normalized = "/" + normalized.lstrip("/")
    return normalized


def is_user_data_path(path: str) -> bool:
    """Whether a container path belongs to the user's own files.

    Providers that keep DeerFlow's virtual paths (local mounts, AIO, Boxlite,
    OpenSandbox, Boxd) label search roots with this. Providers that rewrite
    ``/mnt/user-data`` into another directory (e2b, Tenki) must label the
    original path before rewriting: their backing directory can also hold
    non-user-data trees.
    """
    normalized = normalize_sandbox_path(path)
    return normalized == VIRTUAL_PATH_PREFIX or normalized.startswith(VIRTUAL_PATH_PREFIX + "/")


def user_data_ignore_rules(*, user_data: bool) -> IgnoreRules:
    """The name filter a ``user_data``-labeled root uses, without glob context.

    ``ls`` has no glob to spell out, so its prune list and parser only need the
    root label; ``glob``/``grep`` go through :func:`ignore_rules_for` or
    :func:`should_ignore_path_under_root`, which also honor an explicit glob.
    """
    return _CONTENT_RULES if user_data else _REPOSITORY_RULES


def should_ignore_path(path: str, *, rules: IgnoreRules | None = None) -> bool:
    rules = rules if rules is not None else _REPOSITORY_RULES
    return any(rules.should_ignore(segment) for segment in path.replace("\\", "/").split("/") if segment)


def _match_segments(pattern_parts: tuple[str, ...], path_parts: tuple[str, ...]) -> bool:
    # Positions in ``path_parts`` reachable after consuming each pattern part;
    # ``**`` spans zero or more whole segments, any other part exactly one.
    reachable = {0}
    for part in pattern_parts:
        if part == "**":
            reachable = set(range(min(reachable), len(path_parts) + 1))
        else:
            reachable = {i + 1 for i in reachable if i < len(path_parts) and fnmatch.fnmatchcase(path_parts[i], part)}
        if not reachable:
            return False
    return len(path_parts) in reachable


def should_ignore_path_under_root(path: str, root: str, *, glob: str | None = None, user_data: bool = False) -> bool:
    """Apply :func:`should_ignore_path` to ``path`` as seen from ``root``.

    Ignore patterns are scoped to the search root, the way ``list_dir`` already
    applies them: an ignored name hides its own descendants, so searching
    ``build`` -- or any path below an ignored ancestor -- still returns its
    contents. Testing the absolute path instead silently hides every result as
    soon as the search root, or one of its ancestors, is itself an ignored
    name, so ``glob``/``grep`` reported "no matches" for a directory the local
    walk lists without any trouble.

    ``user_data`` and ``glob`` pick the rule set exactly as
    :func:`ignore_rules_for` does for the local walk: a user-data root treats
    ``*.log`` and ``logs/`` as content, and a glob the caller spelled out wins
    over the defaults. The caller labels the root (see :func:`is_user_data_path`).
    Both arguments are normalized first, so ``/mnt//user-data`` and
    ``/mnt/./user-data`` scope like their canonical spelling instead of falling
    back to an absolute check that sees the root's own name as an ignored one.
    """
    rules = _rules_for_search(glob=glob, user_data=user_data)
    root_clean = normalize_sandbox_path(root) if root else "/"
    path_clean = normalize_sandbox_path(path) if path else path
    if path_clean == root_clean:
        # The caller asked for this exact path. There is nothing relative to
        # test, and an ignored name must not hide what was explicitly
        # requested (a single-file ``grep`` hits this on every match).
        return False
    prefix = "/" if root_clean == "/" else f"{root_clean}/"
    if path_clean.startswith(prefix):
        return should_ignore_path(path_clean[len(prefix) :], rules=rules)
    return should_ignore_path(path_clean, rules=rules)


def path_matches(pattern: str, rel_path: str) -> bool:
    """Match ``rel_path`` (relative to the search root) against a glob pattern.

    A pattern without ``/`` matches the basename at any depth (``*.py``). Any
    other pattern is anchored at the search root, and ``**`` matches zero or
    more directories (``src/**/*.py`` includes ``src/top.py``).
    ``PurePosixPath.match`` is not used for these: it matches from the right
    and treats ``**`` as a single-segment ``*``.
    """
    if "/" not in pattern:
        return PurePosixPath(rel_path).match(pattern)
    return _match_segments(PurePosixPath(pattern).parts, PurePosixPath(rel_path).parts)


def truncate_line(line: str, max_chars: int = DEFAULT_LINE_SUMMARY_LENGTH) -> str:
    line = line.rstrip("\n\r")
    if len(line) <= max_chars:
        return line
    return line[: max_chars - 3] + "..."


def _truncate_line_around_match(line: str, match_start: int, match_length: int, max_chars: int) -> str:
    """Keep the first literal match visible within the preview budget."""
    line = line.rstrip("\n\r")
    match_length = min(match_length, len(line) - match_start)
    ellipsis = "..."
    prefix_budget = max_chars - len(ellipsis)
    if len(line) <= max_chars or match_length <= 0 or match_start + match_length <= prefix_budget:
        return truncate_line(line, max_chars)

    # A shifted window needs a leading ellipsis. Start with room for both
    # ellipses and give any odd character of context to the right.
    body_budget = prefix_budget - len(ellipsis)
    if match_length <= body_budget:
        start = match_start - (body_budget - match_length) // 2
        end = start + body_budget
        if end < len(line):
            return ellipsis + line[start:end] + ellipsis

    # At the tail, spend the trailing ellipsis budget on more left context.
    tail_start = len(line) - prefix_budget
    if tail_start <= match_start:
        return ellipsis + line[tail_start:]

    # The match itself cannot fit. Show its beginning within the budget.
    leading = ellipsis if match_start else ""
    body_budget = prefix_budget - len(leading)
    if body_budget <= 0:
        return (leading + ellipsis)[: max(0, max_chars)]
    return leading + line[match_start : match_start + body_budget] + ellipsis


def is_binary_file(path: Path, sample_size: int = 8192) -> bool:
    with path.open("rb") as handle:
        return b"\0" in handle.read(sample_size)


def find_glob_matches(
    root: Path,
    pattern: str,
    *,
    include_dirs: bool = False,
    max_results: int = 200,
    relative_prefix: str = "",
    user_data: bool = False,
) -> tuple[list[str], bool]:
    matches: list[str] = []
    truncated = False
    root = root.resolve()

    if not root.exists():
        raise FileNotFoundError(root)
    if not root.is_dir():
        raise NotADirectoryError(root)

    rules = ignore_rules_for(root, glob=pattern, user_data=user_data)

    def handle_walk_error(error: OSError) -> None:
        # Entries may disappear or change type during enumeration. Other
        # errors, such as permission failures, must reach the caller rather
        # than being reported as an incomplete successful search.
        if error.errno not in _GREP_RACE_ERRNOS:
            raise error

    for current_root, dirs, files in os.walk(root, onerror=handle_walk_error):
        dirs[:] = [name for name in dirs if not rules.should_ignore(name)]
        # root is already resolved; os.walk builds current_root by joining under root,
        # so relative_to() works without an extra stat()/resolve() per directory.
        rel_dir = Path(current_root).relative_to(root)

        if include_dirs:
            for name in dirs:
                rel_path = (rel_dir / name).as_posix()
                if relative_prefix:
                    rel_path = f"{relative_prefix}/{rel_path}"
                if path_matches(pattern, rel_path):
                    matches.append(str(Path(current_root) / name))
                    if len(matches) >= max_results:
                        truncated = True
                        return matches, truncated

        for name in files:
            if rules.should_ignore(name):
                continue
            rel_path = (rel_dir / name).as_posix()
            if relative_prefix:
                rel_path = f"{relative_prefix}/{rel_path}"
            if path_matches(pattern, rel_path):
                matches.append(str(Path(current_root) / name))
                if len(matches) >= max_results:
                    truncated = True
                    return matches, truncated

    return matches, truncated


def _make_literal_matcher(pattern: str, *, case_sensitive: bool) -> Callable[[str], int | None]:
    if not pattern:
        return lambda _line: 0
    if case_sensitive:

        def find_first(line: str) -> int | None:
            start = line.find(pattern)
            return start if start != -1 else None

        return find_first

    # KMP bounds comparisons by pattern + text length. Matching one character
    # at a time retains re.IGNORECASE's Unicode equivalences without rescanning
    # a long escaped prefix. Full-string casefold would change cases such as ß.
    by_character = {character: re.compile(re.escape(character), re.IGNORECASE).fullmatch for character in set(pattern)}
    character_matches = [by_character[character] for character in pattern]
    failure = [0] * len(pattern)
    prefix_length = 0
    for index in range(1, len(pattern)):
        while prefix_length and not character_matches[prefix_length](pattern[index]):
            prefix_length = failure[prefix_length - 1]
        if character_matches[prefix_length](pattern[index]):
            prefix_length += 1
        failure[index] = prefix_length

    def find_first_ignoring_case(line: str) -> int | None:
        matched = 0
        for index, character in enumerate(line):
            while matched and not character_matches[matched](character):
                matched = failure[matched - 1]
            if character_matches[matched](character):
                matched += 1
                if matched == len(pattern):
                    return index - matched + 1
        return None

    return find_first_ignoring_case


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

    find_literal = _make_literal_matcher(pattern, case_sensitive=case_sensitive) if literal else None
    matches_regex = None if literal else _make_regex_matcher(pattern, case_sensitive=case_sensitive)
    pattern_length = len(pattern)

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
                    match_start = find_literal(line) if find_literal is not None else None
                    if match_start is None and (matches_regex is None or not matches_regex(line)):
                        continue

                    shown = display_line(line) if display_line is not None else line
                    if match_start is not None and shown == line:
                        summary = _truncate_line_around_match(shown, match_start, pattern_length, line_summary_length)
                    else:
                        summary = truncate_line(shown, line_summary_length)
                    matches.append(GrepMatch(path=str(file_path), line_number=line_number, line=summary))
                    if len(matches) >= max_results:
                        truncated = True
                        return matches, truncated
                if coverage is not None:
                    coverage.files += 1
                    coverage.lines += line_number
        except OSError as exc:
            handle_search_error(exc)

    return matches, truncated
