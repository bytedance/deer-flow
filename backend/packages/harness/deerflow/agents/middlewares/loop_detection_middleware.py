"""Middleware to detect and break repetitive tool call loops.

P0 safety: prevents the agent from calling the same tool with the same
arguments indefinitely until the recursion limit kills the run.

Detection strategy:
  1. After each model response, hash the tool calls (name + args).
  2. Reconcile the preceding batch with its results, then track call/result
     fingerprints in a sliding window. A pending call uses its last observed
     result; changed successful results count separately, including file versions.
  3. If the same fingerprint appears >= warn_threshold times, queue a
     "you are repeating yourself — wrap up" warning for the current
     thread/run. The warning is **injected at the next model call** (in
     ``wrap_model_call``) as a ``HumanMessage`` appended to the message
     list, *after* all ToolMessage responses to the previous
     AIMessage(tool_calls).
  4. If it appears >= hard_limit times, strip all tool_calls from the
     response so the agent is forced to produce a final text answer.

Why the warning is injected at ``wrap_model_call`` instead of
``after_model``:

  ``after_model`` fires immediately after the model emits an
  ``AIMessage`` that may carry ``tool_calls``. The tools node has not
  run yet, so no matching ``ToolMessage`` exists in the history. Any
  message we add here lands *between* the assistant's tool_calls and
  their responses. OpenAI/Moonshot reject the next request with
  ``"tool_call_ids did not have response messages"`` because their
  validators require the assistant's tool_calls to be followed
  immediately by tool messages. Anthropic also disallows mid-stream
  ``SystemMessage``. By deferring the warning to ``wrap_model_call``,
  every prior ToolMessage is already present in the request's message
  list and the warning is appended at the end — pairing intact, no
  ``AIMessage`` semantics are mutated.

Tool-name frequency is tracked as an observability metric only. Reaching its
warn or hard-limit threshold records an INFO event and never changes model
messages or control flow. This keeps the metric useful for cost and workload
analysis without treating legitimate batch work as a loop.

The tool-cycle hard stop is opt-in. When ``cycle_hard_calls`` is unset, a
repeating cycle queues one warning at ``cycle_warn_calls`` and does not
strip tool calls. Independent stagnation checks can still stop a cycle
when the same results or errors recur.

Queued warnings are intentionally transient. If a run ends before the
next model request drains a queued warning, ``after_agent`` drops it
instead of carrying it into a later invocation for the same thread. The
hash-based hard-stop path still forces termination when the configured safety
limit is reached.

Detection histories and warning-suppression state are scoped by
``(thread_id, run_id)`` because one compiled graph can serve many runs for
the same conversation. They deliberately survive ``after_agent``: a
single Gateway run may re-enter that graph for hidden goal continuations,
and those continuations share one loop budget. A later user run receives a
fresh budget even when it reuses the graph. Standalone library invocations
that omit ``run_id`` receive an opaque fallback ID anchored to LangGraph's
run-scoped ``Runtime.control`` object, so replacement ``Runtime`` wrappers
share one budget within an invocation while a later invocation starts fresh.

Stop-reason surfacing (#3875 Phase 2):
  Like the token-budget guard, the loop hard stop does NOT raise — it
  strips ``tool_calls`` so the agent loop terminates naturally with a
  final answer. To let the caller (the subagent executor) distinguish a
  loop-capped completion from a clean one, the run that triggered the hard
  stop is recorded in ``_stop_reason`` and exposed via
  :meth:`consume_stop_reason`. The executor collects that reason alongside
  the token-budget guard's so a loop-capped run surfaces as
  ``completed + loop_capped`` and the lead/ledger can tell it was capped
  without parsing result text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import re
import threading
import uuid
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal, override
from urllib.parse import urlsplit

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.runtime import Runtime

from deerflow.agents.middlewares._bounded_dict import BoundedDict
from deerflow.agents.middlewares.audit_context import (
    LOOP_DETECTION_RECORDER_CONTEXT_KEY,
    resolve_audit_recorder,
)
from deerflow.agents.middlewares.model_response import is_empty_stop_response
from deerflow.agents.middlewares.tool_call_args import pair_tool_call_results
from deerflow.agents.middlewares.tool_call_metadata import clone_ai_message_with_tool_calls
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.agents.middlewares.tool_transform_meta import tool_content_fingerprint, tool_result_source_digest
from deerflow.runtime.events.catalog import MIDDLEWARE_LOOP_DETECTION_TAG
from deerflow.utils.messages import LOOP_WARNING_MESSAGE_NAME

if TYPE_CHECKING:
    from deerflow.config.loop_detection_config import LoopDetectionConfig

logger = logging.getLogger(__name__)

# Reserved by the Gateway for checkpoints written by the frequency-cap policy.
LOOP_CAP_STATE_KEY = "loop_cap"

# Defaults — can be overridden via constructor
_DEFAULT_WARN_THRESHOLD = 3  # inject warning after 3 identical calls
_DEFAULT_HARD_LIMIT = 5  # force-stop after 5 identical calls
_DEFAULT_WINDOW_SIZE = 20  # track last N tool calls
_DEFAULT_MAX_TRACKED_THREADS = 100  # LRU limit for tracked thread/run scopes
_DEFAULT_TOOL_FREQ_WARN = 30  # record a metric after 30 calls to one tool type
_DEFAULT_TOOL_FREQ_HARD_LIMIT = 50  # record a second metric after 50 calls
_DEFAULT_CYCLE_MIN_LEN = 2
_DEFAULT_CYCLE_MAX_LEN = 4
# A repeating cycle warns on the same call budget as the per-tool frequency metric.
# The cycle hard stop is off unless a caller sets ``cycle_hard_calls``.
_DEFAULT_CYCLE_WARN_CALLS = _DEFAULT_TOOL_FREQ_WARN
_DEFAULT_CYCLE_HARD_CALLS = None
_DEFAULT_STAGNATION_ENABLED = True
_DEFAULT_PINGPONG_WARN_CYCLES = 2
_DEFAULT_PINGPONG_HARD_CYCLES = 3
_DEFAULT_JITTER_WARN_THRESHOLD = 3
_DEFAULT_JITTER_HARD_LIMIT = 5
_DEFAULT_JITTER_SIMILARITY_THRESHOLD = 0.55
_MAX_PENDING_WARNINGS_PER_RUN = 4
# Stands in for ``read_file``'s omitted ``end_line`` in a call key: the read
# runs to the last line, which is not the same window as any numbered bound.
_OPEN_ENDED_READ = "end"
# Sandbox tools on the generic key path whose ``description`` is only the UI
# explanation of the call. Elsewhere ``description`` can be the operation's
# payload (``update_agent``/``setup_agent`` persist it; MCP tools such as
# ``create_issue`` send it), so it stays in the key.
_UI_NARRATION_TOOLS = frozenset({"bash", "ls", "glob", "grep"})
_FILE_WRITE_TOOLS = frozenset({"write_file", "str_replace"})
_BASH_TOOL_NAMES = frozenset({"bash", "bash_tool"})
_JITTER_TRACKED_TOOLS = frozenset({"web_search", "web_fetch", "bash", "bash_tool", "grep", "glob"})
_ERROR_RESULT_HASH = "error"

_EXCEPTION_CLASS_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Failure))\b")
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+([45]\d\d)\b", re.IGNORECASE)
_CJK_KANA_CLASS = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002a6df\U0002a700-\U0002ee5f\U0002f800-\U0002fa1f\U00030000-\U0003347f\u3041-\u3096\u30a1-\u30fa\u30fc"
_CJK_KANA_RE = re.compile(rf"[{_CJK_KANA_CLASS}]+")
# Keep Hangul words intact during tokenization, but distinguish their search targets too.
_CJK_SEARCH_RE = re.compile(rf"[{_CJK_KANA_CLASS}\uac00-\ud7a3]")
_TOKEN_RE = re.compile(rf"(?P<cjk>[{_CJK_KANA_CLASS}]+)|(?P<word>(?:(?![{_CJK_KANA_CLASS}])[\w./:-])+)")
_BASH_NOISE_FLAGS = frozenset({"-q", "-v", "-vv", "-vvv", "-s", "-x", "--quiet", "--verbose", "--no-header"})
_BASH_NOISE_PREFIXES = ("--tb=", "--color=", "-k")

type _RunScopeKey = tuple[str, str | None]
# Sorted multiset of tool names from one model response (order-insensitive within a batch, duplicates preserved).
type _ToolBatch = tuple[str, ...]
type _ToolCycle = tuple[_ToolBatch, ...]
type _FileVersions = frozenset[tuple[str, str]]
type _ObservationKey = tuple[str, str | None, _FileVersions]

# Deeply nested args cannot be serialized for a key; they collapse to one opaque key.
_UNSERIALIZABLE_ARGS = "<unserializable>"


def _stable_args_key(value: object) -> str | None:
    """Serialize opaque args for a stable key, or None past the recursion limit."""
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError, RecursionError):
        return None


def _normalize_tool_call_args(raw_args: object) -> tuple[dict, str | None]:
    """Normalize tool call args to a dict plus an optional fallback key.

    Some providers serialize ``args`` as a JSON string instead of a dict.
    We defensively parse those cases so loop detection does not crash while
    still preserving a stable fallback key for non-dict payloads.
    """
    if isinstance(raw_args, dict):
        return raw_args, None

    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except (TypeError, ValueError, json.JSONDecodeError, RecursionError):
            return {}, raw_args

        if isinstance(parsed, dict):
            return parsed, None
        return {}, _stable_args_key(parsed)

    if raw_args is None:
        return {}, None

    return {}, _stable_args_key(raw_args)


def _coerce_read_position(value: object) -> int | None:
    """Parse a ``read_file`` line or column, or ``None`` when absent or unusable."""
    try:
        position = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a model-emitted JSON number such as ``1e999`` parses to
        # a float('inf') that ``int()`` rejects. Treat it like any other
        # unusable bound so key derivation cannot crash the after_model hook.
        return None
    return position


def _normalized_read_range(args: dict) -> tuple[int, int | None, int]:
    """Normalize ``read_file``'s line range into one comparable window.

    Omitting ``end_line`` reads through the last line, so it normalizes to
    ``None`` (open-ended) rather than collapsing onto ``start_line``: that keeps
    ``read_file(path)`` and ``read_file(path, start_line=1)`` — the same read,
    written two ways — on a single key. A reversed range is ordered, so one
    window written either way also produces a single key.
    Only explicit equal positive bounds support a column. Column 1 and an
    omitted column produce the same key.

    The window is otherwise kept exact. Quantizing it into 200-line buckets (the
    original heuristic) collapsed every read shorter than a bucket onto its
    neighbours, so an agent paging a file in 40-line chunks tripped the hard
    stop on its fifth *distinct* read — while ``read_file``'s own truncation
    notice tells the model to page with ``start_line``/``end_line``. Bucketing
    cannot separate progress from repetition in general: equality keys can only
    approximate range overlap, and the approximation was erasing the offset that
    distinguishes the two. An exact window still catches the loop this layer
    exists for — the same read emitted over and over — and a loop that jitters
    its bounds remains observable through the per-tool frequency metric.
    """
    start_line = _coerce_read_position(args.get("start_line"))
    end_line = _coerce_read_position(args.get("end_line"))
    start_column = 1
    if start_line is not None and start_line > 0 and start_line == end_line:
        start_column = max(_coerce_read_position(args.get("start_column")) or 1, 1)
    start_line = max(start_line or 1, 1)
    if end_line is not None:
        end_line = max(end_line, 1)
        if end_line < start_line:
            start_line, end_line = end_line, start_line
    return start_line, end_line, start_column


def _stable_tool_key(name: str, args: dict, fallback_key: str | None) -> str:
    """Derive a stable key from the args that change what a call does."""
    if name == "read_file" and fallback_key is None:
        path = args.get("path") or ""
        if not isinstance(path, str):
            # Formatting a nested structure into the key calls repr(), which
            # recurses past the limit for the same payloads _stable_args_key
            # already treats as opaque.
            path = _stable_args_key(path) or _UNSERIALIZABLE_ARGS
        start_line, end_line, start_column = _normalized_read_range(args)
        return f"{path}:{start_line}-{end_line if end_line is not None else _OPEN_ENDED_READ}:{start_column}"

    if fallback_key is not None:
        return fallback_key

    # Every other argument can change what the call does: keying only a salient
    # field (``path``/``url``/``query``...) collapsed paging a URL or a search
    # (``start_index``, ``page``, ``cursor``) and rewriting one skill file onto a
    # single key, so the fifth *distinct* call hard-stopped the run. A sandbox
    # tool's UI narration is dropped, so rewording it cannot make a repeated
    # call look new (#1905).
    if name in _FILE_WRITE_TOOLS:
        # Only a valid description is UI narration. A corrected call must
        # still run after validation failures such as description=null.
        args = args.copy()
        if isinstance(args.get("description"), str):
            del args["description"]
        if name == "write_file" and args.get("append") is False:
            del args["append"]
        # Even an explicit false is illegal alongside a batch of edits.
        if name == "str_replace" and "edits" not in args and args.get("replace_all") is False:
            del args["replace_all"]
    elif name in _UI_NARRATION_TOOLS:
        args = {field: value for field, value in args.items() if field != "description"}
    return _stable_args_key(args) or _UNSERIALIZABLE_ARGS


def _hash_tool_calls(tool_calls: list[dict]) -> str:
    """Deterministic hash of a set of tool calls (name + stable key).

    This is intended to be order-independent: the same multiset of tool calls
    should always produce the same hash, regardless of their input order.
    """
    # Normalize each tool call to a stable (name, key) structure.
    normalized: list[str] = []
    for tc in tool_calls:
        name = tc.get("name", "")
        args, fallback_key = _normalize_tool_call_args(tc.get("args", {}))
        key = _stable_tool_key(name, args, fallback_key)

        normalized.append(f"{name}:{key}")

    # Sort so permutations of the same multiset of calls yield the same ordering.
    normalized.sort()
    blob = json.dumps(normalized, sort_keys=True, default=str)
    return hashlib.md5(blob.encode()).hexdigest()[:12]


def _extract_error_signature(result: ToolMessage) -> str | None:
    """Extract a normalized error class/code from an error ToolMessage.

    Ignores attempt counters, line numbers, and transient prose so identical
    failure modes match across retries while genuine progress across a code
    edit (e.g. ``ImportError`` -> ``AssertionError``) stays distinguishable.
    """
    text = result.content if isinstance(result.content, str) else str(result.content or "")
    # Prefer the most specific Python/runtime exception class mentioned after
    # ToolErrorHandlingMiddleware's outer wrapper (e.g. "failed with RuntimeError: AssertionError: ...").
    # Non-fatal ``*Warning`` classes (e.g. ``DeprecationWarning``) are excluded by
    # ``_EXCEPTION_CLASS_RE`` so trailing warning noise cannot mask the real failure.
    exc_matches = _EXCEPTION_CLASS_RE.findall(text)
    generic_fallback: str | None = None
    if exc_matches:
        non_generic = [name for name in exc_matches if name not in {"RuntimeError", "ToolException", "Exception"}]
        if non_generic:
            return non_generic[-1]
        generic_fallback = exc_matches[-1]

    http_match = _HTTP_STATUS_RE.search(text)
    if http_match:
        return f"HTTP_{http_match.group(1)}"

    lowered = text.lower()
    if "0 results" in lowered or "no results" in lowered or "not found" in lowered:
        return "EmptyOrNotFound"
    if "timeout" in lowered or "timed out" in lowered:
        return "Timeout"
    if "permission denied" in lowered or "forbidden" in lowered:
        return "PermissionDenied"

    metadata = result.additional_kwargs if isinstance(result.additional_kwargs, dict) else {}
    meta = metadata.get(TOOL_META_KEY)
    if isinstance(meta, dict):
        err_type = meta.get("error_type")
        if isinstance(err_type, str):
            normalized_err = err_type.strip()
            # Built-in bash nonzero exits default to error_type="unknown"; keep
            # unclassified failures on Layer 1 exact-call detection instead of
            # merging unrelated commands under one cross-command bucket.
            if normalized_err and normalized_err.lower() != "unknown":
                return f"meta:{normalized_err}"
    return generic_fallback


def _normalize_stem(token: str) -> str:
    """Lightweight deterministic stemmer for English query/command tokens."""
    if len(token) > 5 and token.endswith("ing"):
        return token[:-3]
    if len(token) > 4 and token.endswith("es"):
        return token[:-2]
    if len(token) > 4 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _tokenize_jitter_text(raw: str) -> frozenset[str]:
    """Extract normalized Unicode/CJK-aware tokens for jitter similarity."""
    tokens: set[str] = set()
    has_cjk = _CJK_SEARCH_RE.search(raw) is not None
    for match in _TOKEN_RE.finditer(raw.lower()):
        cjk_run = match.group("cjk")
        if cjk_run is not None:
            if len(cjk_run) == 1:
                tokens.add(cjk_run)
            else:
                for index in range(len(cjk_run) - 1):
                    tokens.add(cjk_run[index : index + 2])
            continue
        word = match.group("word")
        if word is not None and (len(word) >= 2 or (has_cjk and word.isalnum())):
            tokens.add(_normalize_stem(word) if word.isascii() else word)
    return frozenset(tokens)


def _extract_jitter_feature(tool_calls: Sequence[dict]) -> tuple[str, frozenset[str]] | None:
    """Extract normalized (tool_name, token_set) for single-tool jitter detection."""
    if len(tool_calls) != 1:
        return None
    tc = tool_calls[0]
    name = str(tc.get("name") or "")
    if name not in _JITTER_TRACKED_TOOLS:
        return None
    args, fallback_key = _normalize_tool_call_args(tc.get("args", {}))
    if fallback_key is not None:
        raw = fallback_key
    elif name == "web_search":
        raw = str(args.get("query") or "")
    elif name == "web_fetch":
        url = str(args.get("url") or "")
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        raw = f"{parsed.netloc} {parsed.path}"
    elif name in _BASH_TOOL_NAMES:
        cmd = str(args.get("command") or "")
        kept = [part for part in cmd.split() if part not in _BASH_NOISE_FLAGS and not any(part.startswith(prefix) for prefix in _BASH_NOISE_PREFIXES)]
        raw = " ".join(kept)
    else:
        raw = f"{args.get('path', '')} {args.get('pattern', '')}"

    tokens = _tokenize_jitter_text(raw)
    if not tokens:
        return None
    return name, tokens


def _extract_target_signature(tool_calls: Sequence[dict]) -> str | None:
    """Summarize the target file/command/url for semantic ping-pong cycle matching."""
    if len(tool_calls) != 1:
        return None
    tc = tool_calls[0]
    name = str(tc.get("name") or "")
    args, _ = _normalize_tool_call_args(tc.get("args", {}))
    if name in _FILE_WRITE_TOOLS or name == "read_file":
        path = _tool_file_path(tc)
        return f"{name}:{path}" if path else None
    if name in _BASH_TOOL_NAMES:
        feat = _extract_jitter_feature(tool_calls)
        return f"bash:{' '.join(sorted(feat[1]))}" if feat else None
    if name == "web_fetch":
        url = str(args.get("url") or "").rstrip("/")
        return f"web_fetch:{url}" if url else None
    if name == "web_search":
        query = str(args.get("query") or "")
        if _CJK_SEARCH_RE.search(query):
            # Preserve word order and filters, but keep case-only retries
            # equivalent for cycle detection, as in ASCII searches.
            return _search_signature(args, " ".join(query.lower().split()))
        feat = _extract_jitter_feature(tool_calls)
        return _search_signature(args, " ".join(sorted(feat[1]))) if feat else None
    if name in {"grep", "glob"}:
        path = _tool_file_path(tc) or ""
        pattern = str(args.get("pattern") or "")
        return f"{name}:{path}:{pattern}" if (path or pattern) else None
    return None


def _jaccard_similarity(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    union = len(left | right)
    return (len(left & right) / union) if union else 0.0


def _compatible_identifiers(left: frozenset[str], right: frozenset[str]) -> bool:
    """Allow additions without replacing a non-CJK identifier in a shared template."""
    left_non_cjk = frozenset(tok for tok in left if not _CJK_KANA_RE.match(tok))
    right_non_cjk = frozenset(tok for tok in right if not _CJK_KANA_RE.match(tok))
    if left_non_cjk and right_non_cjk and (len(left_non_cjk) < len(left) or len(right_non_cjk) < len(right)):
        return left_non_cjk <= right_non_cjk or right_non_cjk <= left_non_cjk
    return True


# Treat unknown terms as part of the target, regardless of capitalization.
_CJK_SEARCH_QUALIFIERS = frozenset("查询 搜索 最新 实时 详情 详细 汇总 概览 介绍 解説 詳細 検索 即時".split())
_EN_SEARCH_QUALIFIERS = frozenset("tips docs overview reference examples tutorial documentation summary details latest pdf".split())


def _search_filter_scope(args: dict) -> str | None:
    # A provider can override the requested result count. When a larger
    # request actually returns more results, the result hash records progress.
    filters = {k: v for k, v in args.items() if k not in {"query", "max_results"} and v is not None}
    return _hash_tool_calls([{"name": "web_search", "args": filters}]) if filters else None


def _search_signature(args: dict, query: str) -> str:
    return f"web_search:{_search_filter_scope(args) or ''}:{query}"


def _has_quoted_phrase(query: str) -> bool:
    # Apostrophes inside English words are not quotation marks.
    text = re.sub(r"(?<=[a-zA-Z])['’](?=[a-zA-Z])", "", query)
    return any(0 <= text.find(left) < text.rfind(right) for left, right in ('""', "''", "“”", "‘’", "「」", "『』"))


def _trim_cjk_qualifier(word: str) -> str:
    """Trim a joined qualifier only if a complete CJK phrase remains."""
    if word[:2] in _CJK_SEARCH_QUALIFIERS:
        core = word[2:].lstrip("：:")
    elif word[-2:] in _CJK_SEARCH_QUALIFIERS:
        core = word[:-2].rstrip("：:")
    else:
        return word
    return core if len(core) >= 2 and _CJK_KANA_RE.fullmatch(core) else word


def _grep_glob_key(pattern: str) -> str:
    # Match sandbox.search.path_matches: a bare name matches at any depth.
    # Check for a slash before dropping "." so ./*.py stays root-only.
    parts = PurePosixPath(pattern).parts if "/" in pattern else ("**", pattern)
    normalized: list[str] = []
    for part in parts:
        if part == "**" and normalized and normalized[-1] == "**":
            continue
        normalized.append(part)
    return "grep:" + "/".join(normalized)


def _search_jitter_key(call: dict, tokens: frozenset[str], history: Sequence[_CallObservation]) -> str | None:
    """Compare retries within the same search filters, preserving CJK query grouping."""
    args, _ = _normalize_tool_call_args(call.get("args", {}))
    if call.get("name") == "grep":
        # Different file sets can produce identical empty results under one root.
        glob = args.get("glob")
        return _grep_glob_key(glob) if isinstance(glob, str) else None
    query = str(args.get("query") or "")
    if not _CJK_SEARCH_RE.search(query):
        # Token similarity already compares these queries. A new time range is a new search.
        return _search_filter_scope(args)
    if _has_quoted_phrase(query):
        return _search_signature(args, " ".join(query.split()))

    words = query.lower().split()
    # A separate year still belongs to the target.
    if sum(not word.isdecimal() for word in words) == 1:
        return _search_signature(args, " ".join(_trim_cjk_qualifier(word) for word in words))

    terms = [word for i, word in enumerate(words) if 0 < i < len(words) - 1 or word not in _CJK_SEARCH_QUALIFIERS] or words
    # Consider at most one addition, keeping names already in the base.
    core = terms[:-1] if terms[-1] in _EN_SEARCH_QUALIFIERS else [w for w in terms if w not in _EN_SEARCH_QUALIFIERS]
    if core and len(core) + 1 == len(terms):
        base = _search_signature(args, " ".join(core))
        prior = [e for e in history if e.settled and not e.is_error and e.search_key == base]
        if _optional_search_word(terms, core, tokens, prior):
            return base
    return _search_signature(args, " ".join(terms))


def _optional_search_word(terms: list[str], core: list[str], tokens: frozenset[str], prior: Sequence[_CallObservation]) -> bool:
    """Keep changing identifiers distinct even after a generic query."""
    detached = terms[-1] in _EN_SEARCH_QUALIFIERS and (_CJK_SEARCH_RE.search(core[-1]) is not None or re.fullmatch(r"\d+(?:\.\d+)*", core[-1]) is not None)
    # Exclude the proposed modifier itself from the English context.
    english = sum(t.isascii() and t.isalpha() and len(t) > 1 for t in tokens) - 1
    if detached and english >= 2:
        # Count letters in the base, not overlapping bigrams. Numbers stay
        # in the target but do not change which language predominates.
        letters = [c for word in core for c in word if c.isalpha()]
        if sum(c.isascii() for c in letters) > len(letters) // 2:
            return True
    if not any(e.target_signature == e.search_key for e in prior):
        return False
    prior_tokens = [e.jitter_feature[1] for e in prior if e.jitter_feature]
    if not detached:
        # Judge the stable English context against both versions, including
        # the words being swapped. A shared CJK template cannot supply it.
        return all(english > len(tokens | other) // 2 for other in prior_tokens)
    # A suffix can extend the base, but cannot replace another identifier.
    return all(_compatible_identifiers(other, tokens) for other in prior_tokens)


@dataclass(frozen=True, slots=True)
class _CallObservation:
    """Bounded process state; result fingerprints are never persisted or logged."""

    call_hash: str
    message_id: str | None
    result_hash: str | None = None
    raw_result_hash: str | None = None
    written_paths: frozenset[str] = frozenset()
    read_versions: _FileVersions = frozenset()
    edit_versions: _FileVersions = frozenset()
    tool_names: tuple[str, ...] = ()
    jitter_feature: tuple[str, frozenset[str]] | None = None
    target_signature: str | None = None
    is_error: bool = False
    error_signature: str | None = None
    failed_tools: frozenset[str] = frozenset()
    # (tool, call hash, result hash) of each successful call in the batch.
    successes: frozenset[tuple[str, str, str]] = frozenset()
    # Tools with a success that was new when the batch settled. Decided once, so
    # it cannot change when the earlier call leaves the window.
    new_success_tools: frozenset[str] = frozenset()
    tool_error_signatures: tuple[tuple[str, str], ...] = ()
    settled: bool = False
    search_key: str | None = None

    def matches_jitter(self, current: _CallObservation, threshold: float) -> bool:
        if not self.settled or self.jitter_feature is None or current.jitter_feature is None:
            return False
        tool, prior = self.jitter_feature
        current_tool, tokens = current.jitter_feature
        if tool != current_tool or _jaccard_similarity(prior, tokens) < threshold:
            return False
        if tool == "web_search" and not self.is_error:
            return self.search_key == current.search_key
        if tool == "grep" and not self.is_error and self.search_key != current.search_key:
            return False
        return _compatible_identifiers(prior, tokens)

    @property
    def key(self) -> _ObservationKey:
        return self.call_hash, self.result_hash, self.edit_versions

    @property
    def warning_key(self) -> _ObservationKey:
        # A new version can justify a retry, but should not repeat the warning.
        if self.edit_versions:
            return self.call_hash, None, frozenset()
        return self.key

    @property
    def cycle_signature(self) -> tuple[object, ...]:
        """Semantic step key used for period-k ping-pong cycle detection."""
        if self.is_error:
            return ("error", self.tool_names, self.target_signature or self.call_hash, self.error_signature or _ERROR_RESULT_HASH)
        if self.written_paths:
            return ("write", self.tool_names, tuple(sorted(self.written_paths)))
        return ("exact", self.call_hash, self.result_hash)


def _read_version(metadata: dict) -> tuple[str, str] | None:
    """Reuse the read gate's full-file digest, including for a ranged read."""
    mark = metadata.get("deerflow_read_mark")
    if isinstance(mark, dict):
        path, digest = mark.get("path"), mark.get("hash")
        if isinstance(path, str) and path and isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            return path, digest.lower()
    return None


def _success_result_hash(result: ToolMessage, version: tuple[str, str] | None) -> str | None:
    """Fingerprint successful data, ignoring receipt IDs and diagnostic churn."""
    # Compare the data the tool returned, not per-call bytes around it: a budget
    # replacement names a per-call externalized file, and converted content
    # blocks (every MCP result) carry a fresh random block id.
    source_digest = tool_result_source_digest(result)
    try:
        data = source_digest if source_digest is not None else tool_content_fingerprint(result.content)
        blob = json.dumps((data, version), sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(blob.encode()).hexdigest()


def _tool_file_path(tool_call: dict) -> str | None:
    args, _ = _normalize_tool_call_args(tool_call.get("args", {}))
    path = args.get("path")
    return posixpath.normpath(path) if isinstance(path, str) and path else None


def _first_match_path(call: dict) -> str | None:
    """The same first-match edit can consume a different occurrence each time."""
    if call.get("name") != "str_replace":
        return None
    args, _ = _normalize_tool_call_args(call.get("args"))
    if "edits" in args or args.get("replace_all", False) is not False:
        return None
    old, new = args.get("old_str"), args.get("new_str")
    if not isinstance(old, str) or not old or not isinstance(new, str):
        return None
    # Putting the match back can grow a file indefinitely, just like append.
    # The sandbox may preserve CRLF even when the replacement spells LF.
    if old.replace("\r\n", "\n") in new.replace("\r\n", "\n"):
        return None
    return _tool_file_path(call)


def _edit_versions(history: Sequence[_CallObservation], call_hash: str, paths: set[str]) -> _FileVersions:
    """Change an edit's repetition group only on a confirmed new read."""
    if not paths:
        return frozenset()
    pending = paths.copy()
    versions: dict[str, str] = {}
    for entry in reversed(history):
        # A parallel read cannot establish that it ran after a sibling write.
        pending.difference_update(entry.written_paths)
        if entry.settled and entry.read_versions:
            counts = Counter(path for path, _ in entry.read_versions)
            for path, digest in entry.read_versions:
                if path in pending and counts[path] == 1:
                    versions[path] = digest
            pending.difference_update(counts)
        if len(versions) == len(paths):
            break
        if entry.call_hash == call_hash:
            # Lost, ambiguous or invalidated marks are not evidence of progress.
            # Retain the previous count without treating the mark as write access.
            for path, digest in entry.edit_versions:
                versions.setdefault(path, digest)
            break
    return frozenset(versions.items())


def _failed_edit_count(history: Sequence[_CallObservation], call_hash: str, calls: Sequence[dict]) -> int:
    """Count completed batches in which the same first-match edit kept failing."""
    failures = 0
    candidates = {_hash_tool_calls([call]) for call in calls if _first_match_path(call) is not None}
    for entry in reversed(history):
        if not entry.settled or "str_replace" not in entry.tool_names:
            continue
        # Only a complete batch accounts for every edit. A successful retry
        # ends that edit's streak even when it ran without its siblings.
        candidates.difference_update(key for name, key, _ in entry.successes if name == "str_replace")
        if not candidates:
            break
        if entry.call_hash == call_hash and "str_replace" in entry.failed_tools:
            failures += 1
    return failures


def _previous_observation(messages: Sequence, *, distinguish_error_signature: bool = False) -> _CallObservation | None:
    """Read only the preceding response's results, pairing reused IDs per turn."""
    for index in range(len(messages) - 2, -1, -1):
        message = messages[index]
        if not isinstance(message, AIMessage):
            continue
        if not message.tool_calls or not isinstance(message.id, str) or not message.id:
            return None
        tool_names = tuple(str(tc.get("name") or "?") for tc in message.tool_calls)
        jitter_feature = _extract_jitter_feature(message.tool_calls)
        target_sig = _extract_target_signature(message.tool_calls)
        observation = _CallObservation(
            _hash_tool_calls(message.tool_calls),
            message.id,
            tool_names=tool_names,
            jitter_feature=jitter_feature,
            target_signature=target_sig,
        )
        occurrences = pair_tool_call_results(messages[index:-1])
        # Unaddressable calls and incomplete batches cannot establish progress.
        ids = [call.get("id") for call in message.tool_calls]
        if len(occurrences) != len(ids) or any(not isinstance(call_id, str) or not call_id for call_id in ids) or len(set(ids)) != len(ids):
            return observation
        outcomes = []
        written_paths: set[str] = set()
        read_versions = set()
        any_error = False
        error_sigs: list[str] = []
        failed_tools: set[str] = set()
        successes: set[tuple[str, str, str]] = set()
        tool_error_pairs: set[tuple[str, str]] = set()
        for occurrence in occurrences:
            result = occurrence.result
            if result is None:
                continue
            call = occurrence.tool_call
            call_name = str(call.get("name") or "")
            call_hash = _hash_tool_calls([call])
            metadata = result.additional_kwargs if isinstance(result.additional_kwargs, dict) else {}
            meta = metadata.get(TOOL_META_KEY)
            is_err = result.status == "error" or (isinstance(meta, dict) and meta.get("status") == "error")
            if is_err:
                any_error = True
                if call_name:
                    failed_tools.add(call_name)
                sig = _extract_error_signature(result)
                # A changed error class after a write can signal progress for
                # verification commands. Edits already track the target version.
                # Switching error keys on any write would reset even a no-op retry.
                use_signature = distinguish_error_signature and call_name not in _FILE_WRITE_TOOLS
                result_hash = f"{_ERROR_RESULT_HASH}:{sig}" if use_signature and sig else _ERROR_RESULT_HASH
                if sig is not None:
                    error_sigs.append(sig)
                    if call_name:
                        tool_error_pairs.add((call_name, sig))
            else:
                version = _read_version(metadata)
                result_hash = _success_result_hash(result, version)
                if result_hash is None:
                    continue
                if call_name:
                    successes.add((call_name, call_hash, result_hash))
                if call_name == "read_file" and version and version[0] == _tool_file_path(call):
                    read_versions.add(version)
                if result.status == "success" and call_name in _FILE_WRITE_TOOLS and (path := _tool_file_path(call)) is not None:
                    written_paths.add(path)
            outcomes.append((call_hash, result_hash))
        result_hash = hashlib.sha256(json.dumps(sorted(outcomes)).encode()).hexdigest() if len(outcomes) == len(ids) else None
        raw_result_hash = outcomes[0][1] if len(outcomes) == 1 and len(ids) == 1 else None
        merged_err_sig = ",".join(sorted(set(error_sigs))) if error_sigs else None
        return replace(
            observation,
            result_hash=result_hash,
            raw_result_hash=raw_result_hash,
            written_paths=frozenset(written_paths),
            read_versions=frozenset(read_versions),
            is_error=any_error,
            error_signature=merged_err_sig,
            failed_tools=frozenset(failed_tools),
            successes=frozenset(successes),
            tool_error_signatures=tuple(sorted(tool_error_pairs)),
            settled=(len(outcomes) == len(ids)),
        )
    return None


def _predict_result_hash(
    history: Sequence[_CallObservation],
    call_hash: str,
    read_paths: set[str],
    *,
    has_bash: bool = False,
    edit_versions: _FileVersions = frozenset(),
) -> str | None:
    for entry in reversed(history):
        # A completed write can invalidate an older read result or alter the
        # outcome of a subsequent verification command (e.g. pytest after str_replace).
        if not read_paths.isdisjoint(entry.written_paths):
            return None
        if has_bash and entry.written_paths:
            return None
        if entry.call_hash == call_hash and entry.edit_versions == edit_versions:
            return entry.result_hash
    return None


# Warn-level messages ask the agent to wrap up, but must not make it drop work
# it was asked to persist: a subagent whose task names an output file would
# otherwise stop *all* tool calls, including the write that delivers its
# result, and finish as "completed" with nothing on disk. So the wrap-up
# allows a bounded save/read/retry before the final answer, without reusing
# a looping writer or bypassing the read-before-write gate. It also names
# present_files: an agent told only to stop calling tools skipped presenting
# outputs it had already created, so the run failed its delivery check. The
# hard-stop path below is unchanged (it strips tool calls).
_WRAP_UP_INSTRUCTIONS = (
    "If your task asks you to save results to a file, first write what you have collected so far to that file "
    "with a file-writing tool (for example write_file, unless it is the looping tool). "
    "If the writer is itself looping, use a different available file-writing tool. "
    "If a save is blocked by a read-before-write check, read the target file and retry the save once. "
    "Do not use a tool that this warning tells you to stop, or repeat a failed save loop. "
    "If no permitted save path is available or the retry fails, include the collected results in your final answer "
    "and state that the file was not saved. "
    "If present_files is available, present the files you already created in /mnt/user-data/outputs "
    "with one present_files call before answering, unless it is the looping tool. "
    "Then stop calling tools and produce your final answer. "
    "If you cannot complete the task, summarize what you accomplished so far."
)

_WARNING_MSG = "[LOOP DETECTED] You are repeating the same tool calls. Stop repeating them and wrap up now. " + _WRAP_UP_INSTRUCTIONS

_TOOL_CYCLE_WARNING_MSG = "[LOOP DETECTED] The tool requests in your last {count} model responses repeat the cycle {cycle} without producing a final answer. Stop alternating between these tools and wrap up now. " + _WRAP_UP_INSTRUCTIONS

_HARD_STOP_MSG = "[FORCED STOP] Repeated tool calls exceeded the safety limit. Producing final answer with results collected so far."


def _format_pingpong_warning(cycle_tools: Sequence[str], cycles: int, error_sig: str | None) -> str:
    cycle_desc = " -> ".join(cycle_tools)
    err_detail = f" while repeatedly hitting '{error_sig}'" if error_sig else " with no observable state progress"
    return f"[LOOP DETECTED] Stagnant alternating cycle ({cycle_desc}) repeated {cycles} times{err_detail}. Change your strategy, inspect the underlying root cause, or use a different tool instead of cycling. " + _WRAP_UP_INSTRUCTIONS


def _format_jitter_warning(tool_name: str, count: int, error_sig: str | None) -> str:
    err_detail = f" (repeated error: {error_sig})" if error_sig else " with identical stagnant results"
    return (
        f"[LOOP DETECTED] Stagnant argument-jitter loop on '{tool_name}': {count} near-identical calls{err_detail}. "
        "Tweaking minor query or flag variations is not making progress — switch approach or choose another tool. " + _WRAP_UP_INSTRUCTIONS
    )


def _format_error_churn_warning(tool_name: str, count: int, error_sigs: Sequence[str]) -> str:
    classes = ", ".join(sorted(dict.fromkeys(error_sigs))[:4])
    detail = f" rotating across error classes ({classes})" if classes else ""
    return (
        f"[LOOP DETECTED] Unconverged error churn on '{tool_name}': {count} consecutive failing attempts{detail} with no passing run. "
        "Step back, verify the root cause, or try a different strategy instead of oscillating edits. " + _WRAP_UP_INSTRUCTIONS
    )


@dataclass(frozen=True)
class _LoopDecision:
    """A loop-detection transition that may be persisted for audit."""

    message: str
    action: Literal["warn", "hard_stop"]
    detection_layer: Literal["identical_call_set", "pingpong_cycle", "jitter_stagnation", "tool_cycle"]
    tool_names: tuple[str, ...]
    count: int
    threshold: int

    @property
    def hard_stop(self) -> bool:
        return self.action == "hard_stop"


class LoopDetectionMiddleware(AgentMiddleware[AgentState]):
    """Detects and breaks repetitive tool call loops.

    Threshold parameters are validated upstream by :class:`LoopDetectionConfig`;
    construct via :meth:`from_config` to ensure values pass Pydantic validation.

    Args:
        warn_threshold: Number of identical tool call sets before injecting
            a warning message. Default: 3.
        hard_limit: Number of identical tool call sets before stripping
            tool_calls entirely. Default: 5.
        window_size: Size of the sliding window for tracking calls.
            Default: 20.
        max_tracked_threads: Maximum number of thread/run scopes to track before
            evicting the least recently used. The configuration name is retained
            for compatibility. Default: 100.
        tool_freq_warn: Number of same-tool-type calls within a sliding window
            before recording the first frequency metric. It never injects a
            warning or changes control flow. Default: 30.
        tool_freq_hard_limit: Number of same-tool-type calls within a sliding
            window before recording the second frequency metric. It never
            forces a stop. Default: 50.
        tool_freq_overrides: Per-tool overrides for frequency thresholds,
            keyed by tool name. Each value is a ``(warn, hard_limit)`` tuple
            that replaces ``tool_freq_warn`` / ``tool_freq_hard_limit`` for
            that specific tool. Tools not listed here fall back to the global
            thresholds. Overrides tune metric reporting for tools with
            different normal workloads. Default: ``None`` (no overrides).
        cycle_min_len: Minimum cycle length in model responses. Default: 2.
        cycle_max_len: Maximum cycle length in model responses. Default: 4.
        cycle_warn_calls: Minimum number of consecutive tool-requesting model
            responses in a repeating cycle before injecting a warning. Default: 30.
        cycle_hard_calls: Minimum number of consecutive tool-requesting model
            responses in a repeating cycle before forcing a stop. ``None``
            disables the hard stop so the layer only warns. Default: ``None``.
    """

    def __init__(
        self,
        warn_threshold: int = _DEFAULT_WARN_THRESHOLD,
        hard_limit: int = _DEFAULT_HARD_LIMIT,
        window_size: int = _DEFAULT_WINDOW_SIZE,
        max_tracked_threads: int = _DEFAULT_MAX_TRACKED_THREADS,
        tool_freq_warn: int = _DEFAULT_TOOL_FREQ_WARN,
        tool_freq_hard_limit: int = _DEFAULT_TOOL_FREQ_HARD_LIMIT,
        tool_freq_overrides: dict[str, tuple[int, int]] | None = None,
        stagnation_detection_enabled: bool = _DEFAULT_STAGNATION_ENABLED,
        pingpong_warn_cycles: int = _DEFAULT_PINGPONG_WARN_CYCLES,
        pingpong_hard_cycles: int = _DEFAULT_PINGPONG_HARD_CYCLES,
        jitter_warn_threshold: int = _DEFAULT_JITTER_WARN_THRESHOLD,
        jitter_hard_limit: int = _DEFAULT_JITTER_HARD_LIMIT,
        jitter_similarity_threshold: float = _DEFAULT_JITTER_SIMILARITY_THRESHOLD,
        cycle_min_len: int = _DEFAULT_CYCLE_MIN_LEN,
        cycle_max_len: int = _DEFAULT_CYCLE_MAX_LEN,
        cycle_warn_calls: int = _DEFAULT_CYCLE_WARN_CALLS,
        cycle_hard_calls: int | None = _DEFAULT_CYCLE_HARD_CALLS,
    ):
        super().__init__()
        self.warn_threshold = warn_threshold
        self.hard_limit = hard_limit
        self.window_size = window_size
        self.max_tracked_threads = max_tracked_threads
        self.tool_freq_warn = tool_freq_warn
        self.tool_freq_hard_limit = tool_freq_hard_limit
        self.stagnation_detection_enabled = stagnation_detection_enabled
        self.pingpong_warn_cycles = pingpong_warn_cycles
        self.pingpong_hard_cycles = pingpong_hard_cycles
        self.jitter_warn_threshold = jitter_warn_threshold
        self.jitter_hard_limit = jitter_hard_limit
        self.jitter_similarity_threshold = jitter_similarity_threshold
        self._default_tool_freq_thresholds = (tool_freq_warn, tool_freq_hard_limit)
        self._tool_freq_overrides: dict[str, tuple[int, int]] = tool_freq_overrides or {}
        self.cycle_min_len = cycle_min_len
        self.cycle_max_len = cycle_max_len
        self.cycle_warn_calls = cycle_warn_calls
        self.cycle_hard_calls = cycle_hard_calls
        # Layer 3 only inspects the tail, so the name history needs to hold the
        # longest run it compares (whole cycles, rounded up) and no more.
        # With the hard stop disabled, size that window from the warning budget.
        if self.cycle_hard_calls is None:
            cycle_budget = self.cycle_warn_calls
        else:
            cycle_budget = max(self.cycle_warn_calls, self.cycle_hard_calls)
        self._cycle_window = max(cycle_budget + self.cycle_max_len, 2 * self.cycle_max_len)
        # Layer 2's windowed frequency metrics must be able to reach their
        # configured thresholds. Do not reuse Layer 1's ``window_size`` when it
        # is smaller than a frequency threshold; the metric would otherwise be
        # impossible to report for a tight burst.
        self._tool_freq_window = max(
            self.window_size,
            self.tool_freq_hard_limit,
            *(hard for _, hard in self._tool_freq_overrides.values()),
        )
        self._lock = threading.Lock()
        # LangGraph replaces Runtime per graph node but retains one RunControl
        # object for the whole invocation. Map that stable anchor to an opaque
        # token when embedders omit run_id. Keeping the anchor strongly referenced
        # also prevents CPython from reusing its address while the mapping is live;
        # after_agent releases normal invocations and the cap bounds abnormal ones.
        self._fallback_run_ids: OrderedDict[int, tuple[object, str]] = OrderedDict()
        self._max_fallback_run_ids = max(1, self.max_tracked_threads * 2)
        self._history: OrderedDict[_RunScopeKey, list[_CallObservation]] = OrderedDict()
        self._warned: dict[_RunScopeKey, set[_ObservationKey]] = defaultdict(set)
        self._stagnation_warned: dict[_RunScopeKey, set[str]] = defaultdict(set)
        # Windowed per-tool-type frequency: recent tool names per run scope,
        # trimmed to ``window_size`` so the count decays instead of growing
        # monotonically (replaces the old monotonic ``_tool_freq`` integer).
        self._tool_name_history: defaultdict[_RunScopeKey, deque[str]] = defaultdict(deque)
        # Per-run Counter mirroring the deque so freq_count is O(1) instead
        # of scanning the whole window on every tool call. A single high
        # per-tool override (e.g. bash: {hard_limit: 1000}) inflates the window
        # globally, so the scan would cost 1000 per call for every tool; Counter
        # increments on append and decrements on popleft.
        self._tool_name_counter: defaultdict[_RunScopeKey, Counter[str]] = defaultdict(Counter)
        # Per-run set of (tool, metric) pairs already reported in Layer 2.
        # A metric is reported once per burst and re-armed when the windowed
        # count decays below its threshold.
        self._tool_freq_reported: dict[_RunScopeKey, set[tuple[str, str]]] = defaultdict(set)
        # Layer 3: recent tool-name batches per run scope (bounded to the cycle
        # window) and the cycles already warned about, so a cycle warning is
        # enqueued once. Cleared when the tail stops repeating a cycle.
        self._cycle_name_history: defaultdict[_RunScopeKey, deque[_ToolBatch]] = defaultdict(lambda: deque(maxlen=self._cycle_window))
        self._cycle_warned: dict[_RunScopeKey, set[_ToolCycle]] = defaultdict(set)
        # Per-thread/run queue of warnings to inject at the next model call.
        # Populated by ``after_model`` (detection) and drained by
        # ``wrap_model_call`` (injection); see module docstring.
        self._pending_warnings: dict[_RunScopeKey, list[str]] = defaultdict(list)
        self._pending_warning_touch_order: OrderedDict[_RunScopeKey, None] = OrderedDict()
        self._max_pending_warning_keys = max(1, self.max_tracked_threads * 2)
        # Stop reason set when a hard-stop fires (#3875 Phase 2). Keyed by run_id
        # (matching ``TokenBudgetMiddleware``) and bounded — the lead agent's
        # middleware instance is long-lived across many runs, so without a cap
        # an entry would accumulate for every looped lead run. Intentionally NOT
        # cleared by ``after_agent``/``_clear_current_run_pending_warnings`` so
        # the subagent executor can consume it after the run returns; ``reset()``
        # still drops it. The parallel bounded owner map lets
        # ``reset(thread_id)`` remove only that thread's unconsumed reasons;
        # both maps are written, evicted, and popped together under ``_lock``.
        self._stop_reason: BoundedDict[str | None, str] = BoundedDict(1000)
        self._stop_reason_thread_id: BoundedDict[str | None, str] = BoundedDict(1000)

    def release_policy_parameters(self) -> dict[str, object]:
        return {
            "repetition_key": "call_and_result_v3",
            "read_prediction": "refresh_after_successful_write",
            "warn_threshold": self.warn_threshold,
            "hard_limit": self.hard_limit,
            "window_size": self.window_size,
            "max_tracked_threads": self.max_tracked_threads,
            "tool_freq_warn": self.tool_freq_warn,
            "tool_freq_hard_limit": self.tool_freq_hard_limit,
            "tool_freq_overrides": self._tool_freq_overrides,
            "frequency_action": "observe_only",
            "cycle_min_len": self.cycle_min_len,
            "cycle_max_len": self.cycle_max_len,
            "cycle_warn_calls": self.cycle_warn_calls,
            "cycle_hard_calls": self.cycle_hard_calls,
            "stagnation_detection_enabled": self.stagnation_detection_enabled,
            "pingpong_warn_cycles": self.pingpong_warn_cycles,
            "pingpong_hard_cycles": self.pingpong_hard_cycles,
            "jitter_warn_threshold": self.jitter_warn_threshold,
            "jitter_hard_limit": self.jitter_hard_limit,
            "jitter_similarity_threshold": self.jitter_similarity_threshold,
        }

    @classmethod
    def from_config(cls, config: LoopDetectionConfig) -> LoopDetectionMiddleware:
        """Construct from a Pydantic-validated config, trusting its validation."""
        return cls(
            warn_threshold=config.warn_threshold,
            hard_limit=config.hard_limit,
            window_size=config.window_size,
            max_tracked_threads=config.max_tracked_threads,
            tool_freq_warn=config.tool_freq_warn,
            tool_freq_hard_limit=config.tool_freq_hard_limit,
            tool_freq_overrides={name: (o.warn, o.hard_limit) for name, o in config.tool_freq_overrides.items()},
            cycle_min_len=config.cycle_min_len,
            cycle_max_len=config.cycle_max_len,
            cycle_warn_calls=config.cycle_warn_calls,
            cycle_hard_calls=config.cycle_hard_calls,
            stagnation_detection_enabled=config.stagnation_detection_enabled,
            pingpong_warn_cycles=config.pingpong_warn_cycles,
            pingpong_hard_cycles=config.pingpong_hard_cycles,
            jitter_warn_threshold=config.jitter_warn_threshold,
            jitter_hard_limit=config.jitter_hard_limit,
            jitter_similarity_threshold=config.jitter_similarity_threshold,
        )

    def _get_thread_id(self, runtime: Runtime) -> str:
        """Extract thread_id from runtime context for per-thread tracking."""
        thread_id = runtime.context.get("thread_id") if runtime.context else None
        if thread_id:
            return str(thread_id)
        return "default"

    def _get_run_id(self, runtime: Runtime) -> str | None:
        """Extract run_id from runtime context for per-run warning scoping.

        Context presence is authoritative, including an explicit ``None``:
        ``SubagentExecutor`` later consumes the stop reason with its raw,
        possibly-None run_id, so normalizing that value would lose the signal.

        A RunnableConfig run_id exposed through ``Runtime.execution_info`` is
        the next-best stable identifier. If neither source provides one, use
        LangGraph's run-scoped ``Runtime.control`` object as the invocation
        anchor. LangGraph creates replacement Runtime wrappers per graph node,
        but preserves that control object across the invocation. The anchor is
        mapped to an opaque generated token instead of embedding ``id(anchor)``
        in the key, because CPython may reuse an address after garbage
        collection. The bounded map keeps a strong reference while active and
        is released by ``after_agent`` on the normal completion path.
        """
        ctx = getattr(runtime, "context", None)
        if isinstance(ctx, dict) and "run_id" in ctx:
            return ctx["run_id"]

        execution_info = getattr(runtime, "execution_info", None)
        execution_run_id = getattr(execution_info, "run_id", None)
        if execution_run_id is not None:
            return str(execution_run_id)

        control = getattr(runtime, "control", None)
        anchor = control if control is not None else runtime
        anchor_id = id(anchor)
        with self._lock:
            existing = self._fallback_run_ids.get(anchor_id)
            if existing is not None and existing[0] is anchor:
                self._fallback_run_ids.move_to_end(anchor_id)
                return existing[1]

            fallback_run_id = f"__invocation__:{uuid.uuid4().hex}"
            self._fallback_run_ids[anchor_id] = (anchor, fallback_run_id)
            self._fallback_run_ids.move_to_end(anchor_id)
            while len(self._fallback_run_ids) > self._max_fallback_run_ids:
                self._fallback_run_ids.popitem(last=False)
            return fallback_run_id

    def _release_fallback_run_id(self, runtime: Runtime) -> None:
        """Release a completed invocation's fallback anchor, if it used one."""
        ctx = getattr(runtime, "context", None)
        if isinstance(ctx, dict) and "run_id" in ctx:
            return

        execution_info = getattr(runtime, "execution_info", None)
        if getattr(execution_info, "run_id", None) is not None:
            return

        control = getattr(runtime, "control", None)
        anchor = control if control is not None else runtime
        anchor_id = id(anchor)
        with self._lock:
            existing = self._fallback_run_ids.get(anchor_id)
            if existing is not None and existing[0] is anchor:
                self._fallback_run_ids.pop(anchor_id, None)

    def consume_stop_reason(self, run_id: str | None) -> str | None:
        """Pop and return the stop reason the hard-stop set for this run.

        Returns ``"loop_capped"`` when a repeated tool-call loop tripped the hard
        stop during the run — the run still completed with a forced final answer
        (the hard stop strips ``tool_calls`` rather than raising). The subagent
        executor calls this after the run returns so a loop-capped completion
        carries ``stop_reason=loop_capped`` to the lead instead of looking like
        a clean ``completed``. Mirrors ``TokenBudgetMiddleware.consume_stop_reason``;
        popping keeps the dict from accumulating on a reused instance.
        """
        with self._lock:
            reason = self._stop_reason.pop(run_id, None)
            self._stop_reason_thread_id.pop(run_id, None)
            return reason

    def _run_scope_key(self, runtime: Runtime) -> _RunScopeKey:
        """Return the shared tracking key for the current thread/run."""
        return self._get_thread_id(runtime), self._get_run_id(runtime)

    def _pending_key(self, runtime: Runtime) -> _RunScopeKey:
        """Return the pending-warning key for the current thread/run."""
        return self._run_scope_key(runtime)

    def _evict_if_needed(self) -> None:
        """Evict least recently used thread/run scopes if over the limit.

        Must be called while holding self._lock.
        """
        while len(self._history) > self.max_tracked_threads:
            evicted_key, _ = self._history.popitem(last=False)
            self._warned.pop(evicted_key, None)
            self._stagnation_warned.pop(evicted_key, None)
            self._tool_name_history.pop(evicted_key, None)
            self._tool_name_counter.pop(evicted_key, None)
            self._tool_freq_reported.pop(evicted_key, None)
            self._cycle_name_history.pop(evicted_key, None)
            self._cycle_warned.pop(evicted_key, None)
            self._drop_pending_warning_key_locked(evicted_key)
            logger.debug(
                "Evicted loop tracking for thread/run scope (LRU)",
                extra={"thread_id": evicted_key[0], "run_id": evicted_key[1]},
            )

    def _drop_pending_warning_key_locked(self, key: _RunScopeKey) -> None:
        """Drop all pending-warning bookkeeping for one thread/run key.

        Must be called while holding self._lock.
        """
        self._pending_warnings.pop(key, None)
        self._pending_warning_touch_order.pop(key, None)

    def _touch_pending_warning_key_locked(self, key: _RunScopeKey) -> None:
        """Mark a pending-warning key as recently used.

        Must be called while holding self._lock.
        """
        self._pending_warning_touch_order[key] = None
        self._pending_warning_touch_order.move_to_end(key)

    def _prune_pending_warning_state_locked(self, protected_key: _RunScopeKey) -> None:
        """Cap pending-warning state across abnormal or concurrent runs.

        Must be called while holding self._lock.
        """
        overflow = len(self._pending_warning_touch_order) - self._max_pending_warning_keys
        if overflow <= 0:
            return

        candidates = [key for key in self._pending_warning_touch_order if key != protected_key]
        for key in candidates[:overflow]:
            self._drop_pending_warning_key_locked(key)

    def _queue_pending_warning(self, runtime: Runtime, warning: str) -> None:
        """Queue one transient warning for the current thread/run with caps."""
        pending_key = self._pending_key(runtime)
        with self._lock:
            warnings = self._pending_warnings[pending_key]
            if warning not in warnings:
                warnings.append(warning)
            if len(warnings) > _MAX_PENDING_WARNINGS_PER_RUN:
                del warnings[: len(warnings) - _MAX_PENDING_WARNINGS_PER_RUN]
            self._touch_pending_warning_key_locked(pending_key)
            self._prune_pending_warning_state_locked(protected_key=pending_key)

    @staticmethod
    def _detect_cycle(batches: list[_ToolBatch], min_len: int, max_len: int, min_responses: int) -> tuple[_ToolCycle, int] | None:
        """Return the cycle and matched response count for a repeating tail.

        Round the response budget up to whole cycles, requiring at least
        two repetitions, two distinct batches and two distinct tool names per
        cycle. Batches keep their multiplicity, but a cycle that only varies
        the batch size of one tool is not a transition between tools.
        """
        for cycle_len in range(min_len, max_len + 1):
            need = max(2, -(-min_responses // cycle_len)) * cycle_len
            if len(batches) < need:
                continue
            tail = batches[-need:]
            cycle = tail[:cycle_len]
            if len(set(cycle)) < 2 or len({name for batch in cycle for name in batch}) < 2:
                continue
            if all(tail[i : i + cycle_len] == cycle for i in range(0, need, cycle_len)):
                return tuple(cycle), need
        return None

    @staticmethod
    def _cycle_key(cycle: _ToolCycle) -> _ToolCycle:
        """Return the same key for all rotations of a response cycle."""
        return min(cycle[i:] + cycle[:i] for i in range(len(cycle)))

    @staticmethod
    def _format_cycle(cycle: _ToolCycle) -> str:
        return "→".join(batch[0] if len(batch) == 1 else f"[{', '.join(batch)}]" for batch in cycle)

    def _check_pingpong_cycle(
        self,
        history: Sequence[_CallObservation],
        current: _CallObservation,
        scope_key: _RunScopeKey,
    ) -> tuple[_LoopDecision | None, str | None]:
        """Detect consecutive stagnant period-k (k=2, 3) alternating call cycles."""
        settled = [entry for entry in history[:-1] if entry.settled]
        for period in (2, 3):
            if len(settled) < period * self.pingpong_warn_cycles:
                continue
            tail_cycle = settled[-period:]
            pattern = tuple(entry.cycle_signature for entry in tail_cycle)
            # Single-tool repetition (including oscillating single-tool output) belongs to Layer 1.
            if len(set(pattern)) <= 1 or len({entry.tool_names for entry in tail_cycle}) <= 1:
                continue
            # Only fire when the current pending call is actually continuing the cycle
            # (never interrupt an agent that just broke out to save/wrap up).
            if current.tool_names != tail_cycle[0].tool_names:
                continue
            if tail_cycle[0].target_signature is not None and current.target_signature is not None:
                if current.target_signature != tail_cycle[0].target_signature:
                    continue

            cycles = 1
            pos = len(settled) - 2 * period
            while pos >= 0:
                candidate = tuple(entry.cycle_signature for entry in settled[pos : pos + period])
                if candidate == pattern:
                    cycles += 1
                    pos -= period
                else:
                    break

            if cycles < self.pingpong_warn_cycles:
                continue

            # Anti-false-positive guardrail: require at least one repeating error step in
            # the alternating cycle. Purely successful exact-repeat cycles remain handled
            # by Layer 1 so legitimate polling/workflow loops are never prematurely cut.
            has_repeating_error = any(entry.is_error for entry in tail_cycle)
            if not has_repeating_error:
                continue

            cycle_tools = tuple(entry.tool_names[0] if entry.tool_names else "?" for entry in tail_cycle)
            err_sigs = [entry.error_signature for entry in tail_cycle if entry.is_error and entry.error_signature]
            primary_err = err_sigs[0] if err_sigs else None

            if cycles >= self.pingpong_hard_cycles:
                return (
                    _LoopDecision(
                        message=_HARD_STOP_MSG,
                        action="hard_stop",
                        detection_layer="pingpong_cycle",
                        tool_names=current.tool_names,
                        count=cycles,
                        threshold=self.pingpong_hard_cycles,
                    ),
                    None,
                )

            # Canonicalize across cyclic rotations so (A, B, C), (B, C, A), and
            # (C, A, B) share one warn-once key instead of warning on every phase.
            canonical_pattern = min((pattern[i:] + pattern[:i] for i in range(period)), key=repr)
            warn_key = f"pingpong:{period}:{canonical_pattern}"
            if warn_key not in self._stagnation_warned.get(scope_key, set()):
                return (
                    _LoopDecision(
                        message=_format_pingpong_warning(cycle_tools, cycles, primary_err),
                        action="warn",
                        detection_layer="pingpong_cycle",
                        tool_names=current.tool_names,
                        count=cycles,
                        threshold=self.pingpong_warn_cycles,
                    ),
                    warn_key,
                )
        return None, None

    def _check_jitter_stagnation(
        self,
        history: Sequence[_CallObservation],
        current: _CallObservation,
        scope_key: _RunScopeKey,
    ) -> tuple[_LoopDecision | None, str | None]:
        """Detect argument-jitter loops hitting the same failure or empty result."""
        if current.jitter_feature is None:
            return None, None
        tool_name = current.jitter_feature[0]

        similar_settled = [entry for entry in history[:-1] if entry.matches_jitter(current, self.jitter_similarity_threshold)]
        if len(similar_settled) < 2:
            return None, None

        # Exact identical call sets belong to Layer 1; jitter requires at least one varied call hash.
        if all(entry.call_hash == current.call_hash for entry in similar_settled):
            return None, None

        # Cluster stagnant outcomes: either same error signature or identical unchanged non-error result.
        # For non-search tools (bash, grep, glob, web_fetch), require a matching normalized target
        # before treating successful identical output (e.g. "done") as stagnation so batch processing
        # over distinct files/inputs is never interrupted.
        error_clusters: Counter[str] = Counter()
        same_result_clusters: Counter[str] = Counter()
        for entry in similar_settled:
            if entry.is_error:
                if entry.error_signature is not None or (current.target_signature is not None and entry.target_signature == current.target_signature):
                    error_clusters[entry.error_signature or _ERROR_RESULT_HASH] += 1
            elif entry.raw_result_hash is not None:
                if tool_name == "web_search" or (current.target_signature is not None and entry.target_signature == current.target_signature):
                    same_result_clusters[entry.raw_result_hash] += 1

        best_kind: str | None = None
        best_sig: str | None = None
        best_prior_count = 0

        if error_clusters:
            sig, cnt = error_clusters.most_common(1)[0]
            if cnt >= 2:
                best_kind, best_sig, best_prior_count = "error", sig, cnt

        if same_result_clusters:
            sig, cnt = same_result_clusters.most_common(1)[0]
            if cnt >= 2 and cnt > best_prior_count:
                best_kind, best_sig, best_prior_count = "unchanged", sig, cnt

        if best_kind is None:
            return None, None

        stagnant_count = best_prior_count + 1
        err_label = best_sig if best_kind == "error" and best_sig != _ERROR_RESULT_HASH else None

        if stagnant_count >= self.jitter_hard_limit:
            return (
                _LoopDecision(
                    message=_HARD_STOP_MSG,
                    action="hard_stop",
                    detection_layer="jitter_stagnation",
                    tool_names=current.tool_names,
                    count=stagnant_count,
                    threshold=self.jitter_hard_limit,
                ),
                None,
            )

        if stagnant_count >= self.jitter_warn_threshold:
            warn_key = f"jitter:{tool_name}:{best_kind}:{best_sig}"
            if best_kind == "unchanged" and current.search_key is not None:
                # Independent searches can return the same empty result.
                warn_key += ":" + hashlib.sha256(current.search_key.encode("utf-8", "surrogatepass")).hexdigest()
            if warn_key not in self._stagnation_warned.get(scope_key, set()):
                return (
                    _LoopDecision(
                        message=_format_jitter_warning(tool_name, stagnant_count, err_label),
                        action="warn",
                        detection_layer="jitter_stagnation",
                        tool_names=current.tool_names,
                        count=stagnant_count,
                        threshold=self.jitter_warn_threshold,
                    ),
                    warn_key,
                )
        return None, None

    def _check_error_stagnation(
        self,
        history: Sequence[_CallObservation],
        current: _CallObservation,
        scope_key: _RunScopeKey,
    ) -> tuple[_LoopDecision | None, str | None]:
        """Detect repeated identical-error stagnation and unconverged cross-edit error churn.

        Covers two stagnation shapes on tracked tools:
        1. Divergent commands/queries (Jaccard < threshold) hitting the exact same
           concrete error class with no intervening file write or tool success.
        2. Unconverged edit->verify error churn where repeated edits on the same
           target oscillate back to earlier error classes (e.g. ``TypeError`` ->
           ``KeyError`` -> ``TypeError``) or accumulate distinct failing classes
           with zero passing runs in between.
        """
        if not current.tool_names:
            return None, None
        tracked = [name for name in dict.fromkeys(current.tool_names) if name in _JITTER_TRACKED_TOOLS]
        if not tracked:
            return None, None

        for tool_name in tracked:
            prior_errors_no_write: list[tuple[_CallObservation, list[str]]] = []
            target_errors_unconverged: list[tuple[_CallObservation, list[str]]] = []
            saw_write = False

            for entry in reversed(history[:-1]):
                if not entry.settled:
                    continue
                if entry.written_paths:
                    saw_write = True
                    continue
                if tool_name not in entry.tool_names:
                    continue
                # Attribute errors strictly to the paired tool that failed. A
                # parallel success of *tool_name* resets its streak too, unless it
                # only repeats an earlier call with the same result.
                if tool_name not in entry.failed_tools or tool_name in entry.new_success_tools:
                    break
                sigs_for_tool = [sig for t_name, sig in entry.tool_error_signatures if t_name == tool_name]
                if not sigs_for_tool:
                    continue
                if not saw_write:
                    prior_errors_no_write.append((entry, sigs_for_tool))
                if current.target_signature is None or entry.target_signature == current.target_signature:
                    target_errors_unconverged.append((entry, sigs_for_tool))

            # Mode 1: divergent-command identical-error stagnation without intervening edits.
            if len(prior_errors_no_write) >= 2 and not all(entry.call_hash == current.call_hash for entry, _ in prior_errors_no_write):
                sig_counts = Counter(sig for _, entry_sigs in prior_errors_no_write for sig in set(entry_sigs))
                if sig_counts:
                    best_sig, prior_count = sig_counts.most_common(1)[0]
                    if prior_count >= 2:
                        stagnant_count = prior_count + 1
                        if stagnant_count >= self.jitter_hard_limit:
                            return (
                                _LoopDecision(
                                    message=_HARD_STOP_MSG,
                                    action="hard_stop",
                                    detection_layer="jitter_stagnation",
                                    tool_names=current.tool_names,
                                    count=stagnant_count,
                                    threshold=self.jitter_hard_limit,
                                ),
                                None,
                            )

                        if stagnant_count >= self.jitter_warn_threshold:
                            # Share warn_key with _check_jitter_stagnation's error cluster so
                            # the same (tool, error_sig) pattern warns strictly once before hard-stop.
                            warn_key = f"jitter:{tool_name}:error:{best_sig}"
                            if warn_key not in self._stagnation_warned.get(scope_key, set()):
                                return (
                                    _LoopDecision(
                                        message=_format_jitter_warning(tool_name, stagnant_count, best_sig),
                                        action="warn",
                                        detection_layer="jitter_stagnation",
                                        tool_names=current.tool_names,
                                        count=stagnant_count,
                                        threshold=self.jitter_warn_threshold,
                                    ),
                                    warn_key,
                                )

            # Mode 2: unconverged error-class churn across intervening edits (zero successes).
            if saw_write and len(target_errors_unconverged) >= 3:
                sigs = [sig for _, entry_sigs in target_errors_unconverged for sig in entry_sigs]
                distinct_sigs = set(sigs)
                revisited_error = len(sigs) > len(distinct_sigs)
                if revisited_error:
                    churn_warn = max(self.jitter_warn_threshold + 1, 4)
                    churn_hard = churn_warn if self.jitter_hard_limit == self.jitter_warn_threshold else max(churn_warn + 1, self.jitter_hard_limit)
                else:
                    churn_warn = self.jitter_warn_threshold + 2
                    churn_hard = churn_warn if self.jitter_hard_limit == self.jitter_warn_threshold else max(churn_warn + 1, self.jitter_hard_limit + 2)

                churn_count = len(target_errors_unconverged) + 1
                if churn_count >= churn_hard:
                    return (
                        _LoopDecision(
                            message=_HARD_STOP_MSG,
                            action="hard_stop",
                            detection_layer="jitter_stagnation",
                            tool_names=current.tool_names,
                            count=churn_count,
                            threshold=churn_hard,
                        ),
                        None,
                    )

                if churn_count >= churn_warn:
                    warn_target = current.target_signature or tool_name
                    warn_key = f"error_churn:{tool_name}:{warn_target}"
                    if warn_key not in self._stagnation_warned.get(scope_key, set()):
                        return (
                            _LoopDecision(
                                message=_format_error_churn_warning(tool_name, churn_count, sigs),
                                action="warn",
                                detection_layer="jitter_stagnation",
                                tool_names=current.tool_names,
                                count=churn_count,
                                threshold=churn_warn,
                            ),
                            warn_key,
                        )
        return None, None

    def _track_and_check(
        self,
        state: AgentState,
        runtime: Runtime,
    ) -> _LoopDecision | None:
        """Track tool calls and check for loops and multi-turn stagnation.

        Layer 1 catches identical call sets with unchanged results.
        Layer 1.5 catches stagnant period-k ping-pong cycles and argument-jitter
        stagnation when ``stagnation_detection_enabled`` is true.
        Layer 2 tracks tool-name frequency as an observation-only metric.
        Layer 3 checks response batches by tool name even when targets change.

        Returns:
            A structured decision when a detector triggers.
        """
        messages = state.get("messages", [])
        if not messages:
            return None

        last_msg = messages[-1]
        if getattr(last_msg, "type", None) != "ai":
            return None

        scope_key = self._run_scope_key(runtime)
        thread_id, run_id = scope_key
        tool_calls = getattr(last_msg, "tool_calls", None)
        call_hash = _hash_tool_calls(tool_calls) if tool_calls else ""
        read_paths = {path for call in tool_calls or () if call.get("name") == "read_file" and (path := _tool_file_path(call)) is not None}
        edit_paths = {path for call in tool_calls or () if (path := _first_match_path(call)) is not None}
        has_bash = any((call.get("name") in _BASH_TOOL_NAMES) for call in tool_calls or ())

        with self._lock:
            history = self._history.get(scope_key)
            has_prior_write = any(entry.written_paths for entry in history or ())
            previous = _previous_observation(messages, distinguish_error_signature=has_prior_write) if history else None
            if history and previous is not None and history[-1].message_id == previous.message_id and history[-1].call_hash == previous.call_hash:
                # Keep the grouping chosen before this call ran.
                seen = {item for entry in history[:-1] for item in entry.successes}
                history[-1] = replace(
                    previous,
                    search_key=history[-1].search_key,
                    edit_versions=history[-1].edit_versions,
                    new_success_tools=frozenset(item[0] for item in previous.successes - seen),
                )
            if not tool_calls:
                self._cycle_name_history.pop(scope_key, None)
                self._cycle_warned.pop(scope_key, None)
                return None

            # Touch / create entry (move to end for LRU)
            if scope_key in self._history:
                self._history.move_to_end(scope_key)
            else:
                self._history[scope_key] = []
                self._evict_if_needed()

            history = self._history[scope_key]
            # The current tools have not run. Predict their outcome from the
            # most recent matching batch, then settle it on the next response.
            # This preserves warning/stop timing for stagnant calls while a new
            # successful outcome separates prior observations instead of resetting
            # the entire budget (so repeated result cycles still accumulate).
            edit_versions = _edit_versions(history, call_hash, edit_paths)
            result_hash = _predict_result_hash(history, call_hash, read_paths, has_bash=has_bash, edit_versions=edit_versions)
            message_id = last_msg.id if isinstance(last_msg.id, str) and last_msg.id else None
            tool_names_tuple = tuple(str(tc.get("name") or "?") for tc in tool_calls)
            feature = _extract_jitter_feature(tool_calls)
            observation = _CallObservation(
                call_hash,
                message_id,
                result_hash,
                edit_versions=edit_versions,
                tool_names=tool_names_tuple,
                jitter_feature=feature,
                target_signature=_extract_target_signature(tool_calls),
                search_key=_search_jitter_key(tool_calls[0], feature[1], history) if feature and feature[0] in {"web_search", "grep"} else None,
            )
            history.append(observation)
            if len(history) > self.window_size:
                history[:] = history[-self.window_size :]

            warned_hashes = self._warned.get(scope_key)
            if warned_hashes is not None:
                warned_hashes.intersection_update(entry.warning_key for entry in history)
                if not warned_hashes:
                    self._warned.pop(scope_key, None)

            count = sum(entry.key == observation.key for entry in history)
            if edit_versions:
                # A reread can reveal a newly available match. Give the new
                # version a chance, but never renew a whole budget on each read.
                # Only confirmed failures count across versions, not this attempt.
                count = max(count, _failed_edit_count(history, call_hash, tool_calls))
            tool_names = list(tool_names_tuple)

            # --- Layer 1: hash-based (identical call sets) ---
            if count >= self.hard_limit:
                logger.error(
                    "Loop hard limit reached — forcing stop",
                    extra={
                        "thread_id": thread_id,
                        "run_id": run_id,
                        "call_hash": call_hash,
                        "count": count,
                        "tools": tool_names,
                    },
                )
                return _LoopDecision(
                    message=_HARD_STOP_MSG,
                    action="hard_stop",
                    detection_layer="identical_call_set",
                    tool_names=tool_names_tuple,
                    count=count,
                    threshold=self.hard_limit,
                )

            # Warnings admit the whole batch, so they must not skip frequency
            # accounting. Keep one warning candidate until every admitted
            # call has been checked. Only the selected warning is marked/logged.
            warning: _LoopDecision | None = None
            stagnation_warn_key: str | None = None
            if count >= self.warn_threshold and observation.warning_key not in self._warned.get(scope_key, set()):
                warning = _LoopDecision(
                    message=_WARNING_MSG,
                    action="warn",
                    detection_layer="identical_call_set",
                    tool_names=tool_names_tuple,
                    count=count,
                    threshold=self.warn_threshold,
                )

            # --- Layer 1.5: stagnant period-k ping-pong, argument-jitter, & identical-error stagnation ---
            if self.stagnation_detection_enabled:
                for detector in (self._check_pingpong_cycle, self._check_jitter_stagnation, self._check_error_stagnation):
                    decision, warn_key = detector(history, observation, scope_key)
                    if decision is None:
                        continue
                    if decision.hard_stop:
                        logger.error(
                            "Stagnation hard limit reached — forcing stop",
                            extra={
                                "thread_id": thread_id,
                                "run_id": run_id,
                                "detection_layer": decision.detection_layer,
                                "count": decision.count,
                                "tools": tool_names,
                            },
                        )
                        return decision
                    if warning is None:
                        warning = decision
                        stagnation_warn_key = warn_key

            # --- Layer 2: per-tool-type frequency (windowed observation) ---
            # Count tool names for cost/workload metrics, but never turn this
            # signal into a model warning or a hard stop. Legitimate batch work
            # can use one tool repeatedly with different arguments.
            tool_name_history = self._tool_name_history[scope_key]
            name_counter = self._tool_name_counter[scope_key]
            reported_metrics = self._tool_freq_reported[scope_key]
            for tc in tool_calls:
                name = tc.get("name", "")
                if not name:
                    continue
                tool_name_history.append(name)
                name_counter[name] += 1
                while len(tool_name_history) > self._tool_freq_window:
                    old = tool_name_history.popleft()
                    rem = name_counter[old] - 1
                    if rem <= 0:
                        del name_counter[old]
                    else:
                        name_counter[old] = rem
                    old_warn, old_hard = self._tool_freq_overrides.get(old, self._default_tool_freq_thresholds)
                    if rem < old_warn:
                        reported_metrics.discard((old, "warn"))
                    if rem < old_hard:
                        reported_metrics.discard((old, "hard_limit"))

                freq_count = name_counter[name]
                eff_warn, eff_hard = self._tool_freq_overrides.get(name, self._default_tool_freq_thresholds)
                for metric, threshold in (("warn", eff_warn), ("hard_limit", eff_hard)):
                    metric_key = (name, metric)
                    if freq_count >= threshold and metric_key not in reported_metrics:
                        logger.info(
                            "Tool frequency metric reached",
                            extra={
                                "thread_id": thread_id,
                                "run_id": run_id,
                                "tool_name": name,
                                "count": freq_count,
                                "metric": metric,
                                "threshold": threshold,
                                "action": "observe_only",
                            },
                        )
                        reported_metrics.add(metric_key)

            # --- Layer 3: short repeating cycles across model responses ---
            # An unset cycle_hard_calls never hard-stops; the layer only warns once.
            batch_history = self._cycle_name_history[scope_key]
            batch_history.append(tuple(sorted(str(tc.get("name")) for tc in tool_calls if tc.get("name"))))
            recent_batches = list(batch_history)
            if self.cycle_hard_calls is not None:
                hard_cycle = self._detect_cycle(recent_batches, self.cycle_min_len, self.cycle_max_len, self.cycle_hard_calls)
                if hard_cycle:
                    cycle, count = hard_cycle
                    logger.error(
                        "Tool-name cycle hard limit reached — forcing stop",
                        extra={
                            "thread_id": thread_id,
                            "run_id": run_id,
                            "cycle": self._format_cycle(cycle),
                            "count": count,
                        },
                    )
                    return _LoopDecision(
                        message=_HARD_STOP_MSG,
                        action="hard_stop",
                        detection_layer="tool_cycle",
                        tool_names=tuple(name for batch in cycle for name in batch),
                        count=count,
                        threshold=self.cycle_hard_calls,
                    )
            warn_cycle = self._detect_cycle(recent_batches, self.cycle_min_len, self.cycle_max_len, self.cycle_warn_calls)
            if warn_cycle is None:
                # The tail no longer repeats a cycle; let a later one warn again.
                self._cycle_warned.pop(scope_key, None)
            elif warning is None:
                cycle, count = warn_cycle
                key = self._cycle_key(cycle)
                if key not in self._cycle_warned[scope_key]:
                    cycle_text = self._format_cycle(cycle)
                    warning = _LoopDecision(
                        message=_TOOL_CYCLE_WARNING_MSG.format(count=count, cycle=cycle_text),
                        action="warn",
                        detection_layer="tool_cycle",
                        tool_names=tuple(name for batch in cycle for name in batch),
                        count=count,
                        threshold=self.cycle_warn_calls,
                    )
                    self._cycle_warned[scope_key].add(key)
                    logger.warning(
                        "Tool-name cycle detected — injecting warning",
                        extra={
                            "thread_id": thread_id,
                            "run_id": run_id,
                            "cycle": cycle_text,
                            "count": count,
                        },
                    )

            if warning is not None:
                if warning.detection_layer == "identical_call_set":
                    self._warned[scope_key].add(observation.warning_key)
                elif stagnation_warn_key is not None:
                    self._stagnation_warned[scope_key].add(stagnation_warn_key)
                logger.warning(
                    "Repetitive tool calls detected — injecting warning",
                    extra={
                        "thread_id": thread_id,
                        "run_id": run_id,
                        "call_hash": call_hash,
                        "detection_layer": warning.detection_layer,
                        "count": warning.count,
                        "tools": list(warning.tool_names),
                    },
                )
            return warning

    @staticmethod
    def _append_text(content: str | list | None, text: str) -> str | list:
        """Append *text* to AIMessage content, handling str, list, and None.

        When content is a list of content blocks (e.g. Anthropic thinking mode),
        we append a new ``{"type": "text", ...}`` block instead of concatenating
        a string to a list, which would raise ``TypeError``.
        """
        if content is None:
            return text
        if isinstance(content, list):
            return [*content, {"type": "text", "text": f"\n\n{text}"}]
        if isinstance(content, str):
            return content + f"\n\n{text}"
        # Fallback: coerce unexpected types to str to avoid TypeError
        return str(content) + f"\n\n{text}"

    def _record_audit_event(
        self,
        decision: _LoopDecision,
        runtime: Runtime,
    ) -> None:
        """Persist a loop-detection transition without sensitive tool data."""
        recorder, is_subagent, agent_id = resolve_audit_recorder(
            getattr(runtime, "context", None),
            recorder_key=LOOP_DETECTION_RECORDER_CONTEXT_KEY,
        )
        if recorder is None:
            return

        try:
            recorder.record_middleware(
                tag=MIDDLEWARE_LOOP_DETECTION_TAG,
                name=type(self).__name__,
                hook="after_model",
                action=decision.action,
                changes={
                    "is_subagent": is_subagent,
                    "agent_id": agent_id,
                    "detection_layer": decision.detection_layer,
                    "tool_names": list(decision.tool_names),
                    "count": decision.count,
                    "threshold": decision.threshold,
                },
            )
        except Exception:  # noqa: BLE001
            # Audit persistence must never break the agent run.
            logger.warning(
                "Failed to record middleware:loop_detection event",
                exc_info=True,
            )

    def _apply(self, state: AgentState, runtime: Runtime) -> dict | None:
        decision = self._track_and_check(state, runtime)
        if decision is None:
            return None

        # Keep the shared loop-detection lock's critical section bounded; the
        # journal append is cheap and non-blocking but does not belong under it.
        self._record_audit_event(decision, runtime)
        warning = decision.message

        if decision.hard_stop:
            # Record the stop reason so the executor can surface
            # ``stop_reason=loop_capped`` after the run returns (#3875 Phase 2).
            # The hard stop does not raise — it strips tool_calls and lets the
            # run finish with a forced final answer — so without this the caller
            # would see a clean ``completed``. See ``consume_stop_reason``.
            # Written under the lock to match ``TokenBudgetMiddleware``: the lead
            # agent's middleware instance is shared across concurrent Gateway
            # threads, so the bounded-dict write needs the same guard.
            thread_id, run_id = self._run_scope_key(runtime)
            with self._lock:
                self._stop_reason[run_id] = "loop_capped"
                self._stop_reason_thread_id[run_id] = thread_id
            # Also write to runtime.context so the lead worker can read it
            # without needing a reference to this middleware instance (#4176).
            ctx = getattr(runtime, "context", None)
            if isinstance(ctx, dict):
                ctx["stop_reason"] = "loop_capped"
            # Strip tool calls from every provider surface of the last
            # AIMessage (structured, raw, and content blocks) to force text
            # output. With no call left on any surface, the AIMessage no
            # longer requires matching ToolMessage responses, so replacing it
            # here is safe for strict provider pairing validators.
            messages = state.get("messages", [])
            last_msg = messages[-1]
            content = self._append_text(last_msg.content, warning or _HARD_STOP_MSG)
            stripped_msg = clone_ai_message_with_tool_calls(last_msg, [], content=content)
            return {"messages": [stripped_msg]}

        if decision.action == "warn":
            # Defer injection to the next model call. We must NOT alter the
            # AIMessage(tool_calls=...) here (would put framework words in
            # the model's mouth, polluting downstream consumers like
            # MemoryMiddleware), nor insert a separate non-tool message
            # (would break OpenAI/Moonshot tool-call pairing because the
            # tools node has not produced ToolMessage responses yet). The
            # warning is delivered via ``wrap_model_call`` below.
            self._queue_pending_warning(runtime, warning)
            return None

        return None

    def _clear_current_run_pending_warnings(self, runtime: Runtime) -> None:
        """Drop pending warnings owned by the current thread/run."""
        pending_key = self._pending_key(runtime)
        with self._lock:
            self._drop_pending_warning_key_locked(pending_key)

    @staticmethod
    def _format_warning_message(warnings: list[str]) -> str:
        """Merge pending warnings into one prompt message."""
        deduped = list(dict.fromkeys(warnings))
        return "\n\n".join(deduped)

    @override
    def before_agent(self, state: AgentState, runtime: Runtime) -> dict | None:
        # Keep this hook in the compiled graph topology. Pending warnings are
        # already run-scoped; touching sibling runs here would break overlapping
        # invocations, while after_agent and the bounded queue own cleanup.
        return None

    @override
    async def abefore_agent(self, state: AgentState, runtime: Runtime) -> dict | None:
        # Async topology must mirror the sync hook above.
        return None

    @override
    def after_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._apply(state, runtime)

    @override
    async def aafter_model(self, state: AgentState, runtime: Runtime) -> dict | None:
        return self._apply(state, runtime)

    @override
    def after_agent(self, state: AgentState, runtime: Runtime) -> dict | None:
        self._clear_current_run_pending_warnings(runtime)
        self._release_fallback_run_id(runtime)
        return None

    @override
    async def aafter_agent(self, state: AgentState, runtime: Runtime) -> dict | None:
        self._clear_current_run_pending_warnings(runtime)
        self._release_fallback_run_id(runtime)
        return None

    def _drain_pending_warnings(self, runtime: Runtime) -> list[str]:
        """Pop and return all queued warnings for *runtime*'s thread/run."""
        pending_key = self._pending_key(runtime)
        with self._lock:
            warnings = self._pending_warnings.pop(pending_key, [])
            self._pending_warning_touch_order.pop(pending_key, None)
        return warnings

    def _restore_pending_warnings(self, runtime: Runtime, warnings: list[str]) -> None:
        """Requeue warnings taken for a model call that raised or came back empty.

        LLMErrorHandlingMiddleware sits outside this middleware and retries a
        failed call, or an empty stop response, by running this wrap again, so
        the retry must still find the warning. It would not be queued again: it
        is already marked warned.
        """
        if not warnings:
            return
        pending_key = self._pending_key(runtime)
        with self._lock:
            queued = self._pending_warnings[pending_key]
            queued[:0] = [warning for warning in warnings if warning not in queued]
            # Keep the restored warnings at the front; trim what came after them.
            del queued[_MAX_PENDING_WARNINGS_PER_RUN:]
            self._touch_pending_warning_key_locked(pending_key)
            self._prune_pending_warning_state_locked(protected_key=pending_key)

    def _inject_warnings(self, request: ModelRequest, warnings: list[str]) -> ModelRequest:
        """Append *warnings* to the outgoing message list.

        The warning is placed *after* every existing message, including the
        ToolMessage responses to the previous AIMessage(tool_calls). This
        keeps ``assistant tool_calls -> tool_messages`` pairing intact for
        OpenAI/Moonshot, avoids the Anthropic mid-stream SystemMessage
        restriction (we use HumanMessage), and never mutates an existing
        AIMessage.
        """
        if not warnings:
            return request
        new_messages = [
            *request.messages,
            HumanMessage(content=self._format_warning_message(warnings), name=LOOP_WARNING_MESSAGE_NAME),
        ]
        return request.override(messages=new_messages)

    @override
    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelCallResult:
        warnings = self._drain_pending_warnings(request.runtime)
        try:
            response = handler(self._inject_warnings(request, warnings))
        except Exception:
            self._restore_pending_warnings(request.runtime, warnings)
            raise
        if is_empty_stop_response(response):
            self._restore_pending_warnings(request.runtime, warnings)
        return response

    @override
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        warnings = self._drain_pending_warnings(request.runtime)
        try:
            response = await handler(self._inject_warnings(request, warnings))
        except Exception:
            self._restore_pending_warnings(request.runtime, warnings)
            raise
        if is_empty_stop_response(response):
            self._restore_pending_warnings(request.runtime, warnings)
        return response

    def reset(self, thread_id: str | None = None) -> None:
        """Clear tracking state. If thread_id given, clear only that thread."""
        with self._lock:
            if thread_id:
                for mapping in (
                    self._history,
                    self._warned,
                    self._stagnation_warned,
                    self._tool_name_history,
                    self._tool_name_counter,
                    self._tool_freq_reported,
                    self._cycle_name_history,
                    self._cycle_warned,
                ):
                    for key in list(mapping):
                        if key[0] == thread_id:
                            mapping.pop(key, None)
                pending_keys = set(self._pending_warnings) | set(self._pending_warning_touch_order)
                for key in pending_keys:
                    if key[0] == thread_id:
                        self._drop_pending_warning_key_locked(key)
                for run_id, owner_thread_id in list(self._stop_reason_thread_id.items()):
                    if owner_thread_id == thread_id:
                        self._stop_reason.pop(run_id, None)
                        self._stop_reason_thread_id.pop(run_id, None)
            else:
                self._history.clear()
                self._warned.clear()
                self._stagnation_warned.clear()
                self._tool_name_history.clear()
                self._tool_name_counter.clear()
                self._tool_freq_reported.clear()
                self._cycle_name_history.clear()
                self._cycle_warned.clear()
                self._pending_warnings.clear()
                self._pending_warning_touch_order.clear()
                self._stop_reason.clear()
                self._stop_reason_thread_id.clear()
                self._fallback_run_ids.clear()
