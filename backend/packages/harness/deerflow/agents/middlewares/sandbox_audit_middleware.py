"""SandboxAuditMiddleware - bash command security auditing."""

import bisect
import codecs
import fnmatch
import json
import logging
import re
import shlex
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import override

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from deerflow.agents.thread_state import ThreadState

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Command classification rules
# ---------------------------------------------------------------------------

# Executables whose output is dangerous to *execute*. Used by the command
# substitution rules below; ``\b`` prevents matching unrelated names that merely
# start with one of these words (``shellcheck``, ``shasum``, ``pythonic-tool``).
_RISKY_SUBSTITUTION_EXECUTABLES = r"(?:curl|wget|bash|sh|python[\d.]*|ruby|perl|base64)\b"

# A substitution opening one of those executables, in any of its spellings:
# ``$(cmd``, ``<(cmd``, or the backtick form, which has no parenthesis. Sharing
# one opener is what keeps ``eval `curl u` `` from slipping past a rule written
# only for ``eval $(curl u)``.
_RISKY_SUBSTITUTION = rf"(?:[$<]\(\s*|`\s*){_RISKY_SUBSTITUTION_EXECUTABLES}"

# Interpreters that execute a *code string* handed to them as an argument, and
# the flags that receive it: ``-c`` (shells, python), ``-e`` (perl/ruby/node),
# ``-p`` (perl/node print loop), ``-r`` (php). Whatever the flag receives is
# executed, so a risky substitution there is executed too -- the same class as
# ``eval``/``source``, spelled with a flag instead. A here-string (``<<<``)
# reaches the same place through stdin.
#
# These are position-blind on purpose: ``bash -c`` is an execution context
# wherever it appears, including as an argument to something else
# (``xargs sh -c "$(curl url)"``). The leading-flag repetition is bounded so the
# alternation cannot backtrack on long input.
_CODE_STRING_INTERPRETERS = r"(?:(?:ba|da|k|z)?sh|python[\d.]*|perl|ruby|node|php)"
_LEADING_FLAGS = r"(?:-\w+\s+){0,4}"
# Flags before a stdin redirect or program operand also include the bare `-`
# ("read the program from stdin") and long forms. A flag taking its value as the
# next word (`-o pipefail`, `--rcfile f`) can hide either form; its value is
# indistinguishable from a script argument in this heuristic (a documented gap).
_STDIN_SCRIPT_FLAGS = r"(?:--?[-\w]*\s+){0,4}"

# A command position is not always the first character: POSIX shell allows leading
# variable assignments, and exec wrappers keep what follows in command position
# (``FOO=1 $(curl url)``, ``env FOO=1 $(curl url)``, ``nohup $(curl url)``). The
# assignment branch cannot match ``x=$(curl url)`` because it requires whitespace
# between the assignment and the substitution, so value position stays allowed.
# The repetition is bounded to keep the alternation from backtracking on long input.
# The exec wrappers that keep what follows in command position, shared by
# ``_COMMAND_POSITION_PREFIX`` and ``_pipes_into_shell`` so the two lists never drift.
_EXEC_WRAPPERS = r"(?:env|command|builtin|exec|nohup|time|sudo|doas)"
_COMMAND_POSITION_PREFIX = rf"(?:{_EXEC_WRAPPERS}\s+|\w+=\S*\s+){{0,8}}"

# Each pattern is compiled once at import time. They run on the event loop for
# every bash call, over commands of up to 10,000 characters. A rule that scans to
# the end of the command again from every character of a long run (`>>>>`,
# `rm -rrrr`, repeated `base64 -d`) holds the loop for seconds at that length.
# The comments on those rules say how each one avoids that.
_HIGH_RISK_PATTERNS: list[re.Pattern[str]] = [
    # --- original rules (retained) ---
    # The flag word is one token that contains an `r`. The lookahead finds the
    # `r` once instead of trying every split of a long token around one.
    re.compile(r"rm\s+-(?=\S*r)\S*+\s+(/\*?|~/?\*?|/home\b|/root\b)\s*$"),
    re.compile(r"dd\s+if="),
    re.compile(r"mkfs"),
    re.compile(r"cat\s+/etc/shadow"),
    # A redirect target is tried from the first `>` of a run only; every later
    # `>` of the run would reach the same target.
    re.compile(r"(?<!>)>+\s*/etc/"),
    # --- pipe to sh/bash (generalised, replaces old curl|sh rule);
    # exclude logical OR `||` (escaped `\||` and `|&` are caught by `_pipes_into_shell`) ---
    re.compile(r"(?<!\|)\|(?!\|)\s*(ba)?sh\b"),
    # --- eval/source execute a substitution regardless of its position. The `.`
    # spelling is deliberately *not* here: as a path argument (`du -sh . $(curl u)`)
    # a dot is value position, so it is matched in command position only, below. ---
    re.compile(rf"\b(?:eval|source)\s+[\"']?{_RISKY_SUBSTITUTION}"),
    # `eval . $(curl u)` executes the same fetched content one step removed:
    # eval re-parses the dot builtin, which sources the substitution's output.
    # `_COMMAND_POSITION_PREFIX` still admits wrappers (`eval env . $(curl u)`).
    re.compile(rf"\b(?:eval|source)\s+{_COMMAND_POSITION_PREFIX}\.\s+[\"']?{_RISKY_SUBSTITUTION}"),
    # --- an interpreter's code-string flag is an execution context too ---
    re.compile(rf"\b{_CODE_STRING_INTERPRETERS}\s+{_LEADING_FLAGS}-[cepr]\s+[\"']?{_RISKY_SUBSTITUTION}"),
    re.compile(rf"\b{_CODE_STRING_INTERPRETERS}\s+{_LEADING_FLAGS}<<<\s*[\"']?{_RISKY_SUBSTITUTION}"),
    # --- base64 decode piped to execution: `base64`, whitespace, then `-d` and a
    # later `|` on the line where that whitespace ends. The first `base64` of a
    # line leaves the most of that line to search, so it is the only one tried
    # from the line start; the second branch takes a `base64` whose whitespace
    # crosses a newline. The atomic groups keep the first `-d` and the first `|`
    # after it, so a failed line is not searched again. ---
    re.compile(r"(?m)^(?>[^\n]*?base64\s++)(?>.*?-d)(?>.*?\|)|base64[^\S\n]*+\n\s*+(?>.*?-d)(?>.*?\|)"),
    # --- overwrite system binaries ---
    re.compile(r"(?<!>)>+\s*(/usr/bin/|/bin/|/sbin/)"),
    # --- overwrite shell startup files ---
    re.compile(r"(?<!>)>+\s*~/?\.(bashrc|profile|zshrc|bash_profile)"),
    # --- process environment leakage ---
    re.compile(r"/proc/[^/]+/environ"),
    # --- dynamic linker hijack (one-step escalation) ---
    re.compile(r"\b(LD_PRELOAD|LD_LIBRARY_PATH)\s*="),
    # --- bash built-in networking (bypasses tool allowlists) ---
    re.compile(r"/dev/tcp/"),
    # --- fork bomb: fn(){ ... | fn & } (the function name must recur after the
    # pipe; kept byte-identical to _FORK_BOMB_PATTERN in skills/skillscan/orchestrator.py) ---
    re.compile(r"(?P<fn>[^\s(){};|&]{1,64})\(\)\s*\{[^{}]{0,2048}\|\s*[^{}\s&]{0,64}(?P=fn)\s*&"),  # :(){ :|:& };:
    re.compile(r"while\s+true.*&\s*done"),  # while true; do bash & done
]

# Command substitution in *command position*: the substitution result becomes the
# command that runs, so fetched or interpreted content is executed.
#
# These are matched anchored against a single sub-command, never against the whole
# compound string, because position is what distinguishes the two shapes:
#
#   $(curl url)          → executes what was downloaded          → block
#   x=$(curl url)        → captures the output into a variable   → pass
#   echo $(curl url)     → passes the output as an argument      → pass
#
# The previous unanchored rule could not tell them apart and refused everyday
# output capture (issue #4611).
_HIGH_RISK_COMMAND_POSITION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(rf"^{_COMMAND_POSITION_PREFIX}[\"']?\$\(\s*{_RISKY_SUBSTITUTION_EXECUTABLES}"),
    re.compile(rf"^{_COMMAND_POSITION_PREFIX}[\"']?`\s*{_RISKY_SUBSTITUTION_EXECUTABLES}"),
    # `.` is the POSIX spelling of `source` and executes the substitution it is
    # handed. Anchoring keeps it in command position: a dot that is an ordinary
    # path argument (`du -sh . $(curl u)`) stays value position.
    re.compile(rf"^{_COMMAND_POSITION_PREFIX}\.\s+[\"']?{_RISKY_SUBSTITUTION}"),
]

# `cmd < <(curl u)` is only an execution when *nothing* else supplies the
# program: a script operand (`bash < <(curl u) consumer.sh`) or a noexec flag
# (`bash -n < <(curl u)`) keeps the fetched bytes as data, and `.`/`source`
# require a filename, so they never read a program from stdin at all. That is
# more than one anchored pattern can express, so it is decided from the token
# list instead.
_STDIN_SUBSTITUTION_RE = re.compile(rf"<\s*<\s*\(\s*{_RISKY_SUBSTITUTION_EXECUTABLES}[^)]*\)")
_STDIN_TRAILING_OPERATOR_RE = re.compile(r"^\s*(?:$|[|;&<>)(])")
_SHELL_NOEXEC_RE = re.compile(r"(?:^|\s)(?:-n|--noexec)(?=\s|$)")
_SHELL_INTERPRETER_RE = re.compile(r"^(?:ba|da|k|z)?sh$")
_STDIN_INTERPRETER_HEAD_RE = re.compile(rf"^{_COMMAND_POSITION_PREFIX}({_CODE_STRING_INTERPRETERS})\s+({_STDIN_SCRIPT_FLAGS})(?=<\s*<\s*\()")

# An interpreter handed a process substitution as its *operand* (`bash <(curl u)`)
# runs the fetched bytes as the program; the substitution is a filename, not a
# redirect. A script operand in front (`bash script.sh <(curl u)`) keeps it an
# ordinary argument, and a noexec shell (`bash -n <(curl u)`) only parses it.
_PROCESS_SUBSTITUTION_RE = re.compile(rf"<\s*\(\s*{_RISKY_SUBSTITUTION_EXECUTABLES}[^)]*\)")
_PROCESS_SUBSTITUTION_PROGRAM_RE = re.compile(rf"^{_COMMAND_POSITION_PREFIX}({_CODE_STRING_INTERPRETERS})\s+({_STDIN_SCRIPT_FLAGS})(?=<\s*\()")


def _stdin_program_substitution(command: str) -> bool:
    """Return True when *command* feeds a fetched program to an interpreter on stdin.

    The interpreter must be in command position, the process substitution must be
    its stdin redirect, there must be no script operand after the redirect, and a
    shell must not be in noexec mode.
    """
    head = _STDIN_INTERPRETER_HEAD_RE.match(command)
    if head is None:
        return False
    interpreter, flags = head.group(1), head.group(2)
    if _SHELL_INTERPRETER_RE.match(interpreter) and _SHELL_NOEXEC_RE.search(flags):
        return False
    rest = command[head.end() :]
    substitution = _STDIN_SUBSTITUTION_RE.match(rest)
    if substitution is None:
        return False
    return bool(_STDIN_TRAILING_OPERATOR_RE.match(rest[substitution.end() :]))


def _process_substitution_program(command: str) -> bool:
    """Return True when *command* hands a fetched process substitution to an interpreter as its program.

    The interpreter must be in command position and the substitution its first
    operand: a script operand in front keeps it an argument, and a shell in
    noexec mode only parses it.
    """
    head = _PROCESS_SUBSTITUTION_PROGRAM_RE.match(command)
    if head is None:
        return False
    if _SHELL_INTERPRETER_RE.match(head.group(1)) and _SHELL_NOEXEC_RE.search(head.group(2)):
        return False
    return bool(_PROCESS_SUBSTITUTION_RE.match(command[head.end() :]))


_MEDIUM_RISK_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"chmod\s+777"),
    re.compile(r"pip3?\s+install"),
    re.compile(r"apt(-get)?\s+install"),
    # sudo/su: no-op under Docker root; warn so LLM is aware
    re.compile(r"\b(sudo|su)\b"),
    # PATH modification: long attack chain, warn rather than block
    re.compile(r"\bPATH\s*="),
]

# Shell exit markers at the end of the output (mirrors
# ``sandbox.tools._BASH_EXIT_MARKER_TAIL_RE``, plus a bare ``Exit Code: N``):
# local ``Exit Code: N`` and remote ``Command exited with code N``. Remote
# providers emit the latter as the whole output; it is matched after other
# output too, so the warning never lands after either form.
_EXIT_MARKER_TAIL_RE = re.compile(r"(?:(?:^|\n)Exit Code: -?\d+|\n?Command exited with code -?\d+)\s*$")
_SILENT_EXIT_MARKER_RE = re.compile(r"Command exited with code -?\d+")


# A heredoc header and its delimiter: ``<<EOF``, ``<< EOF``, ``<<-EOF``,
# ``<<\EOF``, ``<<'EOF'``, ``<<"EOF"``. Both guards are needed to keep ``<<<``
# (a here-string, which has no body) from opening one: the lookahead rejects it
# at its first ``<``, and the lookbehind stops its trailing ``<<`` from matching
# one character later, where ``<<< "text"`` would otherwise read as a heredoc
# with delimiter ``text``.
_HEREDOC_HEADER = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(?:\\?([A-Za-z_][\w.-]*)|'([^'\n]*)'|\"([^\"\n]*)\")")


def _consume_heredoc_bodies(command: str, pos: int, delimiters: list[str]) -> int:
    """Return the index just past the bodies of the *delimiters* opened so far.

    Bodies are consumed in the order their headers appeared, each running until a
    line whose stripped content equals its delimiter (``<<-`` strips leading tabs,
    which ``strip()`` covers). An unterminated body consumes the rest of the
    string: everything after the header genuinely is body, and there is no later
    statement to find.
    """
    for delimiter in delimiters:
        while pos < len(command):
            newline = command.find("\n", pos)
            if newline == -1:
                return len(command)
            line = command[pos:newline]
            pos = newline + 1
            if line.strip() == delimiter:
                break
        else:
            return len(command)
    return pos


def _split_compound_command(command: str, *, split_pipes: bool = False) -> list[str]:
    """Split a compound command into sub-commands (quote-aware).

    Scans the raw command string so unquoted shell control operators are
    recognised even when they are not surrounded by whitespace
    (e.g. ``safe;rm -rf /`` or ``rm -rf /&&echo ok``). Operators inside
    quotes are ignored. If the command ends with an unclosed quote or a
    dangling escape, return the whole command unchanged (fail-closed —
    safer to classify the unsplit string than silently drop parts).

    Sequencing operators (``&&``, ``||``, ``;``) split, and so does an unquoted
    newline — it separates statements exactly like ``;``, so leaving it joined let
    ``echo hi\\n$(curl url)`` evade the anchored command-position rules that
    ``echo hi; $(curl url)`` triggers, despite identical shell semantics.

    A heredoc body is data, not statements: its newlines and operators are file
    content. Headers (``<<EOF``, ``<<-EOF``, ``<<'EOF'``) are therefore recorded
    as they are read and their bodies consumed verbatim at the newline that
    starts them, so a body line beginning with ``$(curl url)`` is not promoted to
    command position. ``<<<`` is a here-string, not a heredoc, and does not open
    one; neither does a ``<<`` inside ``$(( ... ))`` or ``(( ... ))``, where it is
    a bit shift whose right operand would otherwise read as a delimiter that never
    appears — swallowing the rest of the command. This is a heuristic, not shell
    parsing — the goal is only to avoid manufacturing command positions that the
    shell would never create, and to avoid destroying real ones.

    Pipes do not split by default, because a pipeline is one logical command.
    Pass ``split_pipes=True`` to also split on ``|``, which is what
    command-position detection needs — the word after a pipe starts a new
    command. Rules that span a pipe (``| sh``, ``base64 -d | ...``) are matched by
    the whole-command scan in :func:`_classify_command`, so they are unaffected by
    the extra split.
    """
    parts: list[str] = []
    current: list[str] = []
    pending_heredocs: list[str] = []
    in_single_quote = False
    in_double_quote = False
    arithmetic_depth = 0
    escaping = False
    index = 0

    while index < len(command):
        char = command[index]

        if escaping:
            current.append(char)
            escaping = False
            index += 1
            continue

        if char == "\\" and not in_single_quote:
            current.append(char)
            escaping = True
            index += 1
            continue

        if char == "'" and not in_double_quote:
            in_single_quote = not in_single_quote
            current.append(char)
            index += 1
            continue

        if char == '"' and not in_single_quote:
            in_double_quote = not in_double_quote
            current.append(char)
            index += 1
            continue

        if not in_single_quote and not in_double_quote:
            # ``<<`` inside arithmetic is a bit shift, not a redirection, and a
            # phantom header whose delimiter never appears would swallow the rest
            # of the command. Both ``$(( ... ))`` and the bare arithmetic command
            # ``(( ... ))`` are tracked. An unclosed ``((`` leaves the depth
            # positive, which only disables heredoc detection — newlines keep
            # splitting, so the failure direction stays towards seeing more
            # command positions rather than fewer.
            if char == "(" and command.startswith("((", index):
                arithmetic_depth += 1
                current.append("((")
                index += 2
                continue
            if arithmetic_depth and char == ")" and command.startswith("))", index):
                arithmetic_depth -= 1
                current.append("))")
                index += 2
                continue
            # A header can only start at ``<``; checking that first keeps the
            # regex off every other character of a long command.
            if char == "<" and not arithmetic_depth:
                heredoc = _HEREDOC_HEADER.match(command, index)
                if heredoc:
                    pending_heredocs.append(next(group for group in heredoc.groups() if group is not None))
                    current.append(heredoc.group(0))
                    index = heredoc.end()
                    continue
            if char == "\n":
                # The newline that follows a heredoc header is the statement
                # separator, and its body belongs to the statement being closed.
                if pending_heredocs:
                    body_end = _consume_heredoc_bodies(command, index + 1, pending_heredocs)
                    pending_heredocs = []
                    current.append(command[index:body_end])
                    index = body_end
                else:
                    index += 1
                part = "".join(current).strip()
                if part:
                    parts.append(part)
                current = []
                continue
            if command.startswith("&&", index) or command.startswith("||", index):
                part = "".join(current).strip()
                if part:
                    parts.append(part)
                current = []
                index += 2
                continue
            # Checked after "||" so a single "|" cannot steal that operator.
            if split_pipes and char == "|":
                part = "".join(current).strip()
                if part:
                    parts.append(part)
                current = []
                index += 1
                continue
            if char == ";":
                part = "".join(current).strip()
                if part:
                    parts.append(part)
                current = []
                index += 1
                continue

        current.append(char)
        index += 1

    # Unclosed quote or dangling escape → fail-closed, return whole command
    if in_single_quote or in_double_quote or escaping:
        return [command]

    part = "".join(current).strip()
    if part:
        parts.append(part)
    return parts if parts else [command]


# The text rule in ``_HIGH_RISK_PATTERNS`` catches ``| sh`` and ``| bash``.
# Every other spelling of a pipe into a shell is decided here, on the command
# as bash would lex it, not by a pattern over the raw text: a pattern cannot
# tell a quoted ``|`` (``grep -E 'zsh|ksh'``), an escaped operator (``\>|zsh``
# is a word and a pipe) or a quoted assignment (``FOO='a b' zsh``) from the
# real thing.
# The command is lexed once: quotes, escapes, comments and here-document bodies
# are honoured, every simple command is cut at the control operators, and a
# stack of open groups records which of them read a pipe, so a command inside a
# piped group, process substitution or command substitution reads the pipe too.
# The command word is found by skipping reserved words, redirections,
# assignments, exec wrappers with their flags and runners with their operands.
# A shell reads its program from that stdin only when nothing else supplies it:
# ``-c`` hands it a string (checked in turn, with the same stdin), a script
# operand names a file, ``-n`` / ``-o noexec`` only parse, and ``<&-`` closes
# stdin. A ``<`` / ``<<`` / ``<<<`` redirection does not cut the pipe: zsh reads
# both. ``-s``, ``-`` and ``/dev/stdin`` keep
# it. A ``-c`` string and the words of ``eval`` are checked wherever they
# appear, and ``source`` / ``.`` of ``/dev/stdin`` reads the pipe as a script. A command word or shell argument
# known only at run time (``| $SHELL``, ``| sh $FLAGS``) is out of reach of a
# static check; an argument that may expand to ``-s`` is treated as one, and a
# command substitution that reads the pipe is code when ``eval``, ``-c``,
# ``source`` or a shell operand takes it (``eval "$(cat)"``). zsh's precommand
# modifiers (``noglob``, ``nocorrect``, ``-``), ``repeat N`` and ``emulate MODE -c``
# are skipped or checked the same way: the sandbox prefers zsh.
_EXEC_WRAPPER_NAMES = frozenset(_EXEC_WRAPPERS[3:-1].split("|"))
_WRAPPER_VALUE_FLAGS = {"env": frozenset({"-u", "--unset", "-C", "--chdir"}), "exec": frozenset({"-a"}), "command": frozenset()}
# Programs that run their operand command with the stdin they were given.
_PIPE_RUNNERS = frozenset({"nice", "ionice", "stdbuf", "timeout", "setsid", "taskset", "chrt", "xargs", "flock", "chroot", "busybox"})
_RUNNER_POSITIONAL = frozenset({"flock", "chroot"})  # one operand before the command
# After these an assignment is taken for the command's name (``exec FOO=1 sh``).
_NO_ASSIGNMENT_AFTER = _PIPE_RUNNERS | {"command", "exec", "nohup", "builtin"}
_RUNNER_SKIP_RE = re.compile(r"^(?:[0-9.]+[smhd]?|0x[0-9a-fA-F]+|[A-Z]+|\{\})$")
_STAGE_REDIRECT_RE = re.compile(r"^(\d+|&)?(<<<|<<|<>|<&|>&|>>|>\||<|>)(.*)$", re.S)
_STDIN_REDIRECTS = frozenset({"<", "<>", "<&", "<<", "<<<"})
_STAGE_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
_GROUP_OPEN_WORDS = frozenset({"{", "if", "while", "until", "for", "select"})
_GROUP_CLOSE_WORDS = frozenset({"}", "fi", "done"})
_RESERVED_PREFIX_WORDS = frozenset({"!", "then", "do", "else", "elif"})
_RESERVED_WORDS = _GROUP_OPEN_WORDS | _GROUP_CLOSE_WORDS | _RESERVED_PREFIX_WORDS
_LOOP_HEADER_WORDS = frozenset({"for", "select"})  # their words name a variable, not a command
# zsh precommand modifiers: the next word is the command, run with the same stdin.
# LocalSandbox runs commands with /bin/zsh when it exists.
_ZSH_PRECOMMANDS = frozenset({"noglob", "nocorrect", "-"})
# What ``builtin`` can run that may read the pipe as code.
_BUILTINS_THAT_RUN = frozenset({"source", ".", "eval", "exec", "command", "emulate", "builtin", "noglob", "-"})
# A path that may be the stdin a command was given: ``/dev/stdin`` or a descriptor
# (``3<&0 ... /dev/fd/3`` duplicates it), for ``source`` / ``.`` and a shell operand.
_STDIN_PATH_RE = re.compile(r"^/(?:dev/stdin|dev/fd/\d+|proc/(?:self|\d+)/fd/\d+)$")
# Marks a word that holds a command substitution whose commands read the pipe:
# ``eval "$(cat)"`` and ``sh -c "$(cat)"`` run the piped bytes as code.
_PIPE_FED = "\x00"
_SHELL_VALUE_LONG_OPTIONS = frozenset({"--rcfile", "--init-file"})
_SHELL_NO_RUN_LONG_OPTIONS = frozenset({"--version", "--help"})
_HEREDOC_DELIMITER_END = frozenset(" \t\n|&;<>()")
# ``sh -c 'sh -c "..."'`` nests; past this depth the command is blocked unread.
_MAX_NESTED_SHELLS = 4


_SHELL_NAMES = ("sh", "bash", "dash", "ksh", "zsh")
# ``${:-sh}`` / ``${X:-sh}`` / ``${X-sh}``: a default written into the command (zsh needs no name)
# ``${X:=sh}``, ``${X+sh}``: the word an expansion puts there when it is not the variable's own value
_DEFAULT_EXPANSION_RE = re.compile(r"\$\{[~=^]*(?:\([^)]*\))?(?:[A-Za-z_0-9]+:?|:)[-=+]([^${}`]+)\}")


_BRACE_RE = re.compile(r"(?<!\$)\{([^{}]*)\}")
_BRACE_RANGE_RE = re.compile(r"(.)\.\.(.)")


def _first_option(match: re.Match[str]) -> str:
    """The text the first word of a brace expansion has for this group."""
    body = match.group(1)
    if "," in body:  # ``{,sh}`` drops the empty word, so ``sh`` comes first
        return next((option for option in body.split(",") if option), "")
    single = _BRACE_RANGE_RE.fullmatch(body)
    return single.group(1) if single else body  # zsh runs ``{sh}`` as sh


def _first_brace_word(word: str) -> str:
    for _ in range(3):  # ``${:-{sh,}}``: the inner group first, a bounded number of passes
        expanded = _BRACE_RE.sub(_first_option, word)
        if expanded == word:
            break
        word = expanded
    return word


def _command_name(word: str) -> str:
    """The name of the program a command word runs.

    zsh turns ``=sh`` into the path of sh, and ``${:-sh}`` is sh in zsh (and in
    bash when the variable is unset).
    """
    word = _first_brace_word(word)  # ``{sh,}``, ``{s..s}h``
    word = _DEFAULT_EXPANSION_RE.sub(lambda default: default.group(1), word)  # also ``${:-s}h``, ``/bin/${:-sh}``
    if word.startswith("=") and len(word) > 1:
        word = word[1:]
    return word.rsplit("/", 1)[-1]


def _noglob_literal(word: str) -> bool:
    """Whether zsh's ``noglob`` leaves this command word as it is written.

    It stops globs and ``{a,b}`` groups, but ``{s..s}h`` and a group a ``${...}``
    puts there still expand.
    """
    if any(char in word for char in "*?["):
        return True
    group = _BRACE_RE.search(word)
    return group is not None and "${" not in word and ".." not in group.group(1)


def _is_shell_word(word: str, glob: bool = True) -> bool:
    if not glob and _noglob_literal(word):
        return False  # ``noglob /b?n/sh``, ``noglob {sh,}``: zsh looks for a file with that very name
    name = _command_name(word).lower()  # ``SH`` finds sh where file names ignore case
    if "$" in name or "`" in name:
        return False
    if any(char in name for char in "*?["):  # ``/bin/s[h]``, ``/bin/z*sh``: the shell finds the file
        return glob and any(fnmatch.fnmatchcase(shell, name) for shell in _SHELL_NAMES)
    return bool(_SHELL_INTERPRETER_RE.match(name))


def _heredoc_delimiter(command: str, index: int) -> tuple[int, str]:
    """Read the delimiter word of a ``<<`` redirection starting at ``index``; returns (end, delimiter)."""
    length = len(command)
    if index < length and command[index] == "-":
        index += 1
    while index < length and command[index] in " \t":
        index += 1
    delimiter: list[str] = []
    while index < length and command[index] not in _HEREDOC_DELIMITER_END:
        char = command[index]
        if char in "'\"":
            end = command.find(char, index + 1)
            if end == -1:
                return length, ""
            delimiter.append(command[index + 1 : end])
            index = end + 1
        elif char == "\\" and index + 1 < length:
            delimiter.append(command[index + 1])
            index += 2
        else:
            delimiter.append(char)
            index += 1
    return index, "".join(delimiter)


def _shell_tokens(command: str) -> list[tuple[str, str]]:
    """Lex ``command`` into ("word", raw) and ("op", operator) tokens.

    One pass, quote-aware. ``(``, ``$(``, a backquote, ``<(`` and ``>(`` open a
    group and ``)`` closes it, also from inside double quotes, where the lexer
    returns to the quoted word afterwards. A word holding a substitution is
    marked with ``$`` so it never reads as a literal command name. The body of a
    here-document is skipped when its delimiter line is found. bash runs the
    complete lines before an unclosed quote and rejects the rest, so only the
    tokens of those lines are returned then.
    """
    tokens: list[tuple[str, str]] = []
    word: list[str] = []
    saved_words: list[list[str]] = []
    closes_into_quote: list[bool] = []
    paren_depths: list[int] = []  # plain ( ... ) open inside each substitution
    heredocs: list[tuple[str, bool]] = []  # (delimiter, strip tabs) whose body follows the next newline
    lines: dict[tuple[str, bool], list[int]] | None = None  # line text -> offsets after each such line
    in_double = False
    line_start = 0  # tokens of the complete lines before the current one
    quote_line_start = 0
    arithmetic_end = -1  # ``<<`` before this offset is a shift inside (( ... ))
    index = 0
    length = len(command)

    def flush() -> None:
        if word:
            tokens.append(("word", "".join(word)))
            word.clear()

    while index < length:
        char = command[index]
        if char == "\\":
            if command.startswith("\\\n", index):
                index += 2  # a line continuation joins the lines
                continue
            word.append(command[index : index + 2])
            index += 2
            continue
        if char == "$" and command.startswith("$'", index) and not in_double:
            # ANSI-C quoting: backslash escapes, including \', end at the next bare '.
            end = index + 2
            while end < length and command[end] != "'":
                end += 2 if command[end] == "\\" else 1
            if end >= length:
                return tokens[:line_start]
            word.append(command[index : end + 1])
            index = end + 1
            continue
        if char in "($" and command.startswith("((", index + (char == "$")) and index >= arithmetic_end:
            depth, scan = 0, index + (char == "$")
            while scan < length:
                depth += {"(": 1, ")": -1}.get(command[scan], 0)
                if depth == 0:
                    break
                scan += 1
            arithmetic_end = scan
        if char == "$" and command.startswith("$(", index) or char == "`":
            # A substitution is a group of its own inside the current word.
            word.append("$")
            saved_words.append(word)
            word = []
            closes_into_quote.append(in_double)
            paren_depths.append(0)
            in_double = False
            tokens.append(("op", "$("))
            index += 1 if char == "`" else 2
            if char == "`":
                end = command.find("`", index)
                if end == -1:
                    return tokens[:line_start]
                tokens.extend(_shell_tokens(command[index:end]))
                tokens.append(("op", ")"))
                in_double = closes_into_quote.pop()
                paren_depths.pop()
                word = saved_words.pop()
                index = end + 1
            continue
        if in_double:
            if char == '"':
                in_double = False
            word.append(char)
            index += 1
            continue
        if char == '"':
            in_double = True
            quote_line_start = line_start
            word.append(char)
            index += 1
            continue
        if char == "'":
            end = command.find("'", index + 1)
            if end == -1:
                return tokens[:line_start]
            word.append(command[index : end + 1])
            index = end + 1
            continue
        if char in " \t":
            flush()
            index += 1
            continue
        if char == "#" and not word:
            end = command.find("\n", index)
            index = length if end == -1 else end
            continue
        if char in "<>" and command.startswith("(", index + 1):
            word.append("$")  # the substitution is a /dev/fd path known at run time
            saved_words.append(word)
            word = []
            closes_into_quote.append(False)
            paren_depths.append(0)
            tokens.append(("op", "$("))
            index += 2
            continue
        if command.startswith("<<", index) and not command.startswith("<<<", index) and index >= arithmetic_end:
            end, delimiter = _heredoc_delimiter(command, index + 2)
            if delimiter:
                heredocs.append((delimiter, command.startswith("<<-", index)))
            # An unquoted delimiter expands $(...) in the body, which may read the pipe.
            quoted = any(mark in command[index + 2 : end] for mark in "'\"\\")
            word.append(command[index:end] if quoted else command[index:end] + "$")
            index = end
            continue
        if char in "<>":
            # A redirection stays in the word, with a following & or | (>&, <&, >|).
            word.append(char)
            index += 1
            if index < length and command[index] in "&|":
                word.append(command[index])
                index += 1
            continue
        if char == "&" and command.startswith("&>", index):
            word.append("&>")
            index += 2
            continue
        if char in "|&;\n()":
            flush()
            if char == "(" and paren_depths:
                paren_depths[-1] += 1
            elif char == ")" and paren_depths and paren_depths[-1]:
                paren_depths[-1] -= 1
            elif char == ")" and closes_into_quote:
                tokens.append(("op", ")"))
                in_double = closes_into_quote.pop()
                paren_depths.pop()
                word = saved_words.pop()
                index += 1
                continue
            two = command[index : index + 2]
            op = two if two in ("||", "|&", "&&", ";;") else char
            tokens.append(("op", op))
            index += len(op)
            if op == "\n":
                if heredocs:
                    if lines is None:
                        lines = {}
                        offset = 0
                        for text in command.split("\n"):
                            offset += len(text) + 1
                            lines.setdefault((text, False), []).append(offset)
                            lines.setdefault((text.lstrip("\t"), True), []).append(offset)
                    for delimiter, strip in heredocs:
                        after = lines.get((delimiter, strip), [])
                        found = bisect.bisect_right(after, index)
                        if found < len(after):
                            index = after[found]  # bash reads the body as data, not commands
                    heredocs.clear()
                line_start = len(tokens)
            continue
        word.append(char)
        index += 1
    if in_double:
        return tokens[:quote_line_start]
    flush()
    return tokens


_LOCALE_QUOTE_RE = re.compile(r'(?<!\\)\$"')
_ANSI_C_RE = re.compile(r"\$'((?:[^'\\]|\\.)*)'")


def _ansi_c(match: re.Match[str]) -> str:
    """``$'\\x73h'`` is ``sh`` in bash and zsh."""
    try:
        text = codecs.decode(match.group(1), "unicode_escape")
    except ValueError:
        text = match.group(1)
    return shlex.quote(text)


def _dequote(word: str) -> str:
    word = _ANSI_C_RE.sub(_ansi_c, word)
    word = _LOCALE_QUOTE_RE.sub('"', word)  # bash's ``$"sh"`` is "sh" outside a translated locale
    try:
        return "".join(shlex.split(word))
    except ValueError:
        return word


def _redirect_span(words: list[str], index: int) -> tuple[int, bool, bool] | None:
    """(words it spans, whether it cuts the pipe in every shell, whether bash reads it instead of the pipe)
    for a redirection at ``words[index]``, else None."""
    match = _STAGE_REDIRECT_RE.match(words[index])
    if match is None:
        return None
    fd, operator, target = match.groups()
    width = 1
    if not target:
        target = words[index + 1] if index + 1 < len(words) else ""
        width = 2
    if operator not in _STDIN_REDIRECTS or fd not in (None, "0"):
        return width, False, False
    if operator == "<&":
        return width, target == "-", target == "-"  # ``<&3`` may be a copy of the pipe (``3<&0``)
    # zsh (MULTIOS, on by default) reads both: ``cat x | zsh </dev/null`` still runs x,
    # and so do ``<<<``, ``<<`` and ``<file``. Only closing stdin cuts the pipe.
    return width, False, not (_STDIN_PATH_RE.match(target) or "$" in target or "`" in target)


def _runs_text(text: str, stdin_replaced: bool, depth: int) -> bool:
    """True when the shell code ``text`` (a ``-c`` string) runs a pipe.

    A command word known only at run time (``sh -c "$x"``) may be the pipe's own
    text when stdin is the pipe (``read -r x; sh -c "$x"``).
    """
    if text.lstrip()[:1] in ("$", "`") and not stdin_replaced:
        return True
    return _pipes_into_shell(text, reads_pipe=not stdin_replaced, depth=depth + 1)


def _shell_runs_stdin(args: list[str], stdin_replaced: bool, depth: int, inner: bool = False, program: str = "") -> bool:
    """True when a shell started with ``args`` runs the program on its stdin, or runs a ``-c`` string that does.

    ``program`` is the shell's name: only zsh takes ``--emulate NAME``; the others refuse it and run nothing.
    """
    options: list[str] = []
    index = 0
    while index < len(args):  # redirections may sit anywhere among the arguments
        redirect = _redirect_span(args, index)
        if redirect:
            stdin_replaced = stdin_replaced or redirect[1] or (inner and redirect[2])
            index += redirect[0]
            continue
        options.append(args[index])
        index += 1
    command_string = from_stdin = noexec = other_option = False
    index = 0
    while index < len(options):
        arg = options[index]
        if _PIPE_FED in arg:
            return True
        if ("$" in arg or "`" in arg) and not command_string:
            return not stdin_replaced  # an expansion may be ``-s`` or nothing at all
        if arg in ("-", "--"):
            index += 1
            break
        if arg in _SHELL_NO_RUN_LONG_OPTIONS or arg.startswith("--emulate="):
            return False
        if arg == "--emulate":
            if not program.endswith("zsh") or index + 1 >= len(options) or other_option:
                return False  # zsh takes ``--emulate`` only before any other option
            index += 2
            continue
        other_option = True
        if arg.startswith("--"):
            index += 2 if arg in _SHELL_VALUE_LONG_OPTIONS else 1
            continue
        if len(arg) < 2 or arg[0] not in "-+":
            break
        index += 1
        for letter in arg[1:]:
            if letter in "oO":
                noexec = noexec or (arg[0] == "-" and index < len(options) and options[index] == "noexec")
                index += 1
            elif arg[0] == "-":
                command_string = command_string or letter == "c"
                from_stdin = from_stdin or letter == "s"
                noexec = noexec or letter == "n"
    if noexec:
        return False
    operands = options[index:]
    if command_string:
        return bool(operands) and _runs_text(operands[0], stdin_replaced, depth)
    if stdin_replaced:
        return False
    return from_stdin or not operands or bool(_STDIN_PATH_RE.match(operands[0]))


def _stage_runs_shell(words: list[str], depth: int = 0, reads: bool = True, inner: bool = False) -> bool:
    """True when one simple command runs a pipe as a shell program.

    ``reads`` says whether its stdin is a pipe; either way a ``-c`` string or
    the words of ``eval`` are checked for a pipe of their own. ``inner`` says
    the command sits in the body of zsh's ``repeat`` or ``time``, where a ``<``
    replaces the pipe as it does in bash: MULTIOS only joins the pipe with the
    redirections of the command the pipe feeds.
    """
    stdin_replaced = bash_replaced = not reads
    via_xargs = after_precommand = literal = False
    # The last precommand modifier, wrapper or runner met; whether a runner such as env or
    # nice came before (they look the next word up as a program); whether only nocorrect did.
    last, external, only_nocorrect = "", False, True
    index = 0
    while index < len(words):
        word = words[index]
        if not word:
            index += 1
            continue
        redirect = _redirect_span(words, index)
        if redirect:
            stdin_replaced = stdin_replaced or redirect[1] or (inner and redirect[2])
            bash_replaced = bash_replaced or redirect[2]
            index += redirect[0]
            continue
        if _STAGE_ASSIGNMENT_RE.match(word):
            if after_precommand or last in _NO_ASSIGNMENT_AFTER:
                return False  # ``noglob FOO=1 sh``, ``exec FOO=1 sh``: a command named FOO=1
            index += 1
            continue
        head = re.split(r"[<>]", word, maxsplit=1)[0]  # ``sh<file``: the word ends at the redirection
        first = word[len(head) :] if head != word else (words[index + 1] if index + 1 < len(words) else None)

        def rest(head: str = head, word: str = word, index: int = index) -> list[str]:
            """The words after the command name (built only on the way out, to stay linear)."""
            return ([word[len(head) :]] if head != word else []) + words[index + 1 :]

        name = _command_name(head)
        if name in ("source", ".") and first is not None:
            return _PIPE_FED in first or (bool(_STDIN_PATH_RE.match(first)) and not stdin_replaced)
        if "$" in head and first is not None and _is_shell_word(first):
            # ``$( : ) sh``: an empty expansion
            return _shell_runs_stdin(rest()[1:], stdin_replaced, depth, inner, _command_name(first))
        if name in _ZSH_PRECOMMANDS or (name == "builtin" and last):
            if last == "env" and name == "-":
                index += 1  # ``env - sh``: env's own option, to start from an empty environment
                continue
            if external or last == "command":
                return False  # ``env noglob sh``, ``command noglob sh``: no program has that name
            if name == "nocorrect" and not only_nocorrect:
                return False  # zsh reads ``nocorrect`` only before any other modifier
        if name in ("exec", "builtin") and external:
            return False  # ``nice exec sh``: exec is no program either
        if name in _ZSH_PRECOMMANDS:
            after_precommand = after_precommand or name != "nocorrect"  # ``nocorrect FOO=1 sh`` runs sh
            literal = literal or name == "noglob"  # ``noglob /bin/s[h]`` looks for that very name
            last, only_nocorrect = name, only_nocorrect and name == "nocorrect"
            index += 1
            continue
        if name == "builtin" and first not in _BUILTINS_THAT_RUN:
            return False  # ``builtin sh``: no shell is a builtin, so nothing runs
        if name == "emulate":  # ``emulate sh -c 'cmd'`` runs cmd with the same stdin
            args = rest()
            if any(_PIPE_FED in arg for arg in args):
                return True
            string = args.index("-c") + 1 if "-c" in args else len(args)
            if any(arg.startswith("-") and "L" in arg for arg in args[: string - 1]):
                return False  # zsh refuses ``-L`` together with ``-c`` and runs nothing
            return string < len(args) and _runs_text(args[string], stdin_replaced, depth)
        if name == "eval":
            args = rest()
            if any(_PIPE_FED in arg for arg in args):
                return True
            if any("$" in arg or "`" in arg for arg in args) and not stdin_replaced:
                # ``read -r l; eval "echo $l"``: eval parses again what a variable holds, and
                # with the pipe on stdin that may be the pipe's own text
                return True
            return _pipes_into_shell(" ".join(args), reads_pipe=not stdin_replaced, depth=depth + 1)
        if name in _PIPE_RUNNERS:
            last, external, only_nocorrect = name, True, False
            via_xargs = via_xargs or name == "xargs"
            index += 1
            positional = name in _RUNNER_POSITIONAL
            while index < len(words) and (words[index][:1] == "-" != words[index] or _RUNNER_SKIP_RE.match(words[index]) or positional):
                if not words[index].startswith("-") and not _RUNNER_SKIP_RE.match(words[index]):
                    positional = False
                index += 1
            continue
        if name == "time":
            inner = True  # zsh runs the rest as the body of its ``time`` keyword
        if name == "time" and bash_replaced and first is not None and first.startswith("-"):
            return False  # zsh's ``time`` keyword takes no option, and bash's ``time`` reads the redirected stdin
        if name not in _EXEC_WRAPPER_NAMES:
            # ``xargs sh -c '{}'`` runs what the pipe carries as arguments.
            return _is_shell_word(head, glob=not literal) and ((via_xargs and not stdin_replaced) or _shell_runs_stdin(rest(), stdin_replaced, depth, inner, name))
        last, external, only_nocorrect = name, external or name == "env", False
        index += 1
        value_flags = _WRAPPER_VALUE_FLAGS.get(name, frozenset())
        while index < len(words) and words[index].startswith("-") and words[index] != "-":
            flag = words[index]
            index += 1
            if flag == "--":
                break
            if name == "command" and flag in ("-v", "-V"):
                return False
            if name == "env" and (flag.startswith(("-S", "--split-string")) and flag not in ("-S", "--split-string")):
                split = flag.split("=", 1)[1] if flag.startswith("--") else flag[2:]
                words = words[:index] + split.split() + words[index:]  # ``env -S'sh -s'``
                continue
            if name == "env" and flag in ("-S", "--split-string") and index < len(words):
                words = words[:index] + words[index].split() + words[index + 1 :]  # ``env -S 'sh -s'``
                continue
            if flag in value_flags:
                index += 1
            elif name not in _WRAPPER_VALUE_FLAGS and index < len(words) and not words[index].startswith("-"):
                if _is_shell_word(words[index]):
                    shell = _command_name(words[index])
                    return _shell_runs_stdin(words[index + 1 :], stdin_replaced, depth, inner, shell)
                if index + 1 < len(words) and _is_shell_word(words[index + 1]):
                    shell = _command_name(words[index + 1])
                    return _shell_runs_stdin(words[index + 2 :], stdin_replaced, depth, inner, shell)
    return False


def _replaces_stdin(words: list[str]) -> bool:
    """True when the redirections in ``words`` give bash a stdin other than the pipe."""
    index = 0
    while index < len(words):
        redirect = _redirect_span(words, index)
        if redirect is None:
            return False
        if redirect[2]:
            return True
        index += redirect[0]
    return False


def _only_redirections(words: list[str]) -> bool:
    """True when ``words`` is nothing but redirections."""
    index = 0
    while index < len(words):
        redirect = _redirect_span(words, index)
        if redirect is None:
            return False
        index += redirect[0]
    return True


def _redirected_groups(tokens: list[tuple[str, str]]) -> set[int]:
    """Offsets of the ``(`` / ``{`` / ``if`` ... tokens whose group has its stdin redirected.

    ``( sh ) <&-`` closes the stdin of everything inside. Any other ``<`` joins
    the pipe under zsh's MULTIOS, except on a group that zsh's ``time`` (or
    ``repeat N`` before a subshell) runs: there it replaces the pipe as in bash.
    """
    replaced: set[int] = set()
    timed: set[int] = set()
    words: list[str] = []  # the words since the last operator
    after_time = False
    stack: list[int | None] = []
    closed: int | None = None  # the group just closed, while its redirections follow
    after_close: list[str] = []
    at_start = True

    def settle() -> None:
        index = 0
        while closed is not None and index < len(after_close):
            redirect = _redirect_span(after_close, index)
            if redirect is None:
                return
            if redirect[1] or (closed in timed and redirect[2]):
                replaced.add(closed)
                return
            index += redirect[0]

    for offset, (kind, text) in enumerate(tokens):
        if kind == "op":
            settle()
            if text == "(" and (words[-1:] == ["time"] or words[-2:-1] == ["repeat"]):
                timed.add(offset)
            closed, after_close, at_start, words, after_time = None, [], True, [], False
            if text in ("(", "$("):
                stack.append(offset if text == "(" else None)
            elif text == ")" and stack:
                closed = stack.pop()
            continue
        words.append(text)
        if closed is not None:
            after_close.append(_dequote(text))
        elif at_start and text == "time":
            after_time = True
        elif at_start and text in _GROUP_OPEN_WORDS:
            stack.append(offset)
            if after_time:
                timed.add(offset)
            after_time = False
        elif at_start and text in _GROUP_CLOSE_WORDS and stack:
            closed = stack.pop()
        elif not (at_start and text in _RESERVED_PREFIX_WORDS):
            at_start = False
    settle()
    return replaced


def _pipes_into_shell(command: str, reads_pipe: bool = False, depth: int = 0) -> bool:
    """True when a command that reads a pipe, directly or from a piped group, runs it as a shell program.

    ``reads_pipe`` says the whole of ``command`` already reads one, as the
    string of ``sh -c`` or the words of ``eval`` do.
    """
    if depth > _MAX_NESTED_SHELLS:
        return True
    tokens = _shell_tokens(command)
    redirected = _redirected_groups(tokens)
    # Each open group: [reads a pipe, after_pipe, outer words, a command inside read the pipe].
    groups: list[list] = []
    words: list[tuple[int, str]] = []  # (token offset, raw word)
    after_pipe = False
    pipe_pending_newline = False
    mark_next = False  # the next word holds a substitution that read the pipe

    def close_group() -> list:
        group = groups.pop()
        if group[3] and groups:
            groups[-1][3] = True
        return group

    def inside() -> bool:
        return groups[-1][0] if groups else reads_pipe

    def run(current: list[tuple[int, str]]) -> bool:
        start = 0
        reads = after_pipe or inside()
        prefix: list[tuple[int, str]] = []  # redirections before a reserved word (zsh accepts them)
        in_body = timed = False
        raw = [word for _, word in current]
        while start < len(current):
            offset, reserved = current[start]
            redirect = _redirect_span(raw, start)
            if redirect:
                prefix.extend(current[start : start + redirect[0]])
                start += redirect[0]
                continue
            if reserved == "repeat" and start + 1 < len(current):  # zsh ``repeat N cmd`` / ``repeat N { ... }``
                start += 2
                in_body = True
                prefix = []  # redirections before ``repeat`` join the pipe under zsh
                continue
            if reserved == "time" and start + 1 < len(current) and current[start + 1][1] in _GROUP_OPEN_WORDS:
                start += 1  # zsh ``time { ... }`` times the group
                in_body = timed = True
                prefix = []
                continue
            if reserved not in _RESERVED_WORDS:
                break
            if reserved in _GROUP_OPEN_WORDS:
                prefix = []  # they apply to the group, and the group reads the pipe under zsh
                groups.append([reads and offset not in redirected, False, None, False])
                reads = inside()  # what follows in this command is inside the group
            elif reserved in _GROUP_CLOSE_WORDS and groups:
                close_group()
                reads = inside()
            start += 1
            if reserved in _LOOP_HEADER_WORDS:
                return False
        rest = prefix + current[start:]
        # zsh ends ``{ sh }`` without a ``;``, also before a redirection (``{ sh } <f``)
        tail = len(rest)
        while tail > 1 and rest[tail - 1][1] != "}":
            tail -= 1
        trailing = [word for _, word in rest[tail:]]
        closes = tail > 1 and bool(groups) and _only_redirections(trailing)
        cut = False
        if closes:
            rest = rest[: tail - 1]
            # ``{ sh } 0<&-`` closes the group's stdin; after ``time`` a ``<`` replaces it (bash and zsh)
            cut = "<&-" in trailing or "0<&-" in trailing or (timed and _replaces_stdin(trailing))
        if not rest:
            return False
        if reads and groups:
            groups[-1][3] = True
        found = not cut and _stage_runs_shell([_dequote(word) for _, word in rest], depth, reads, in_body)
        if closes:
            close_group()
        return found

    for offset, (kind, text) in enumerate(tokens):
        if kind == "word":
            words.append((offset, _PIPE_FED + text if mark_next else text))
            mark_next = pipe_pending_newline = False
            continue
        if text == "\n" and pipe_pending_newline:
            continue  # a newline right after a pipe continues the pipeline
        if text in ("(", "$("):
            if text == "(" and run(words):
                return True
            reads = (after_pipe or inside()) and offset not in redirected
            groups.append([reads, after_pipe, words if text == "$(" else None, False])
            words = []
            after_pipe = False
            continue
        if run(words):
            return True
        words = []
        if text == ")":
            if groups:
                _, after_pipe, outer, fed = close_group()
                if outer is not None:
                    words = outer
                    mark_next = fed
            continue
        after_pipe = text in ("|", "|&")
        pipe_pending_newline = after_pipe
    return run(words)


def _matches_high_risk(candidate: str) -> bool:
    """Return True if *candidate* (one sub-command) matches any high-risk rule."""
    if any(pattern.search(candidate) for pattern in _HIGH_RISK_PATTERNS):
        return True
    # Anchored: only meaningful for a single sub-command, not a compound string.
    return any(pattern.match(candidate) for pattern in _HIGH_RISK_COMMAND_POSITION_PATTERNS)


def _classify_single_command(command: str) -> str:
    """Classify a single (non-compound) command. Return 'block', 'warn', or 'pass'."""
    normalized = " ".join(command.split())

    if _matches_high_risk(normalized):
        return "block"

    if _stdin_program_substitution(normalized):
        return "block"

    if _process_substitution_program(normalized):
        return "block"

    # Also try shlex-parsed tokens for high-risk detection
    try:
        tokens = shlex.split(command)
        joined = " ".join(tokens)
        if _matches_high_risk(joined):
            return "block"
    except ValueError:
        # Heredocs and other multiline shell forms may be valid bash but
        # unparseable by shlex. Raw high-risk patterns were already checked.
        pass

    for pattern in _MEDIUM_RISK_PATTERNS:
        if pattern.search(normalized):
            return "warn"

    return "pass"


def _classify_command(command: str) -> str:
    """Return 'block', 'warn', or 'pass'.

    Strategy:
    1. First scan the *whole* raw command against high-risk patterns. This
       catches structural attacks like ``while true; do bash & done`` or
       ``:(){ :|:& };:`` that span multiple shell statements — splitting them
       on ``;`` would destroy the pattern context.
    2. Then split compound commands (e.g. ``cmd1 && cmd2 ; cmd3``) and
       classify each sub-command independently. The most severe verdict wins.
    """
    # Pass 1: whole-command high-risk scan (catches multi-statement patterns)
    normalized = " ".join(command.split())
    for pattern in _HIGH_RISK_PATTERNS:
        if pattern.search(normalized):
            return "block"
    if _pipes_into_shell(command):
        return "block"

    # Pass 2: per-sub-command classification. Pipes split here too, because the
    # word after a pipe starts a new command position (``echo hi | $(curl ...)``).
    sub_commands = _split_compound_command(command, split_pipes=True)
    worst = "pass"
    for sub in sub_commands:
        verdict = _classify_single_command(sub)
        if verdict == "block":
            return "block"  # short-circuit: can't get worse
        if verdict == "warn":
            worst = "warn"
    return worst


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------


class SandboxAuditMiddleware(AgentMiddleware[ThreadState]):
    """Bash command security auditing middleware.

    For every ``bash`` tool call:
    1. **Command classification**: regex + shlex analysis grades commands as
       high-risk (block), medium-risk (warn), or safe (pass).
    2. **Audit log**: every bash call is recorded as a structured JSON entry
       via the standard logger (visible in gateway.log).

    High-risk commands (e.g. ``rm -rf /``, ``curl url | bash``) are blocked:
    the handler is not called and an error ``ToolMessage`` is returned so the
    agent loop can continue gracefully.

    Medium-risk commands (e.g. ``pip install``, ``chmod 777``) are executed
    normally; a warning is appended to the tool result so the LLM is aware.
    """

    state_schema = ThreadState

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _get_thread_id(self, request: ToolCallRequest) -> str | None:
        runtime = request.runtime  # ToolRuntime; may be None-like in tests
        if runtime is None:
            return None
        ctx = getattr(runtime, "context", None) or {}
        thread_id = ctx.get("thread_id") if isinstance(ctx, dict) else None
        if thread_id is None:
            cfg = getattr(runtime, "config", None) or {}
            thread_id = cfg.get("configurable", {}).get("thread_id")
        return thread_id

    _AUDIT_COMMAND_LIMIT = 200

    def _write_audit(self, thread_id: str | None, command: str, verdict: str, *, truncate: bool = False) -> None:
        audited_command = command
        if truncate and len(command) > self._AUDIT_COMMAND_LIMIT:
            audited_command = f"{command[: self._AUDIT_COMMAND_LIMIT]}... ({len(command)} chars)"
        record = {
            "timestamp": datetime.now(UTC).isoformat(),
            "thread_id": thread_id or "unknown",
            "command": audited_command,
            "verdict": verdict,
        }
        logger.info("[SandboxAudit] %s", json.dumps(record, ensure_ascii=False))

    def _build_block_message(self, request: ToolCallRequest, reason: str) -> ToolMessage:
        tool_call_id = str(request.tool_call.get("id") or "missing_id")
        return ToolMessage(
            content=f"Command blocked: {reason}. Please use a safer alternative approach.",
            tool_call_id=tool_call_id,
            name="bash",
            status="error",
        )

    def _append_warn_to_result(self, result: ToolMessage | Command, command: str) -> ToolMessage | Command:
        """Append a warning note to the tool result for medium-risk commands."""
        if not isinstance(result, ToolMessage):
            return result
        warning = f"\n\n⚠️ Warning: `{command}` is a medium-risk command that may modify the runtime environment."
        if isinstance(result.content, list):
            new_content = list(result.content) + [{"type": "text", "text": warning}]
        else:
            content = str(result.content)
            if _SILENT_EXIT_MARKER_RE.fullmatch(content.strip()):
                # The whole output IS the exit marker; evidence consumers
                # fullmatch it, so any added text would erase the failure.
                return result
            # Keep a trailing exit marker last: evidence consumers anchor on
            # it to recover the real shell status (see sandbox/tools.py).
            marker = _EXIT_MARKER_TAIL_RE.search(content)
            cut = marker.start() if marker else len(content)
            new_content = content[:cut] + warning + content[cut:]
        # model_copy keeps additional_kwargs (deerflow_tool_meta), artifact and id.
        return result.model_copy(update={"content": new_content})

    # ------------------------------------------------------------------
    # Input sanitisation
    # ------------------------------------------------------------------

    # Normal bash commands rarely exceed a few hundred characters.  10 000 is
    # well above any legitimate use case yet a tiny fraction of Linux ARG_MAX.
    # Anything longer is almost certainly a payload injection or base64-encoded
    # attack string.
    _MAX_COMMAND_LENGTH = 10_000

    def _validate_input(self, command: str) -> str | None:
        """Return ``None`` if *command* is acceptable, else a rejection reason."""
        if not command.strip():
            return "empty command"
        if len(command) > self._MAX_COMMAND_LENGTH:
            return "command too long"
        if "\x00" in command:
            return "null byte detected"
        return None

    # ------------------------------------------------------------------
    # Core logic (shared between sync and async paths)
    # ------------------------------------------------------------------

    def _pre_process(self, request: ToolCallRequest) -> tuple[str, str | None, str, str | None]:
        """
        Returns (command, thread_id, verdict, reject_reason).
        verdict is 'block', 'warn', or 'pass'.
        reject_reason is non-None only for input sanitisation rejections.
        """
        args = request.tool_call.get("args", {})
        raw_command = args.get("command")
        command = raw_command if isinstance(raw_command, str) else ""
        thread_id = self._get_thread_id(request)

        # ① input sanitisation — reject malformed input before regex analysis
        reject_reason = self._validate_input(command)
        if reject_reason:
            self._write_audit(thread_id, command, "block", truncate=True)
            logger.warning("[SandboxAudit] INVALID INPUT thread=%s reason=%s", thread_id, reject_reason)
            return command, thread_id, "block", reject_reason

        # ② classify command
        verdict = _classify_command(command)

        # ③ audit log
        self._write_audit(thread_id, command, verdict)

        if verdict == "block":
            logger.warning("[SandboxAudit] BLOCKED thread=%s cmd=%r", thread_id, command)
        elif verdict == "warn":
            logger.warning("[SandboxAudit] WARN (medium-risk) thread=%s cmd=%r", thread_id, command)

        return command, thread_id, verdict, None

    # ------------------------------------------------------------------
    # wrap_tool_call hooks
    # ------------------------------------------------------------------

    @override
    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        if request.tool_call.get("name") != "bash":
            return handler(request)

        command, _, verdict, reject_reason = self._pre_process(request)
        if verdict == "block":
            reason = reject_reason or "security violation detected"
            return self._build_block_message(request, reason)
        result = handler(request)
        if verdict == "warn":
            result = self._append_warn_to_result(result, command)
        return result

    @override
    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        if request.tool_call.get("name") != "bash":
            return await handler(request)

        command, _, verdict, reject_reason = self._pre_process(request)
        if verdict == "block":
            reason = reject_reason or "security violation detected"
            return self._build_block_message(request, reason)
        result = await handler(request)
        if verdict == "warn":
            result = self._append_warn_to_result(result, command)
        return result
