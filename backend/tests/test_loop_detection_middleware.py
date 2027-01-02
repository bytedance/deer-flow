"""Tests for LoopDetectionMiddleware."""

import asyncio
import copy
import json
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import tool as as_tool
from pydantic import PrivateAttr

from deerflow.agents.middlewares import loop_detection_middleware as loop_detection_module
from deerflow.agents.middlewares.loop_detection_middleware import (
    _HARD_STOP_MSG,
    _MAX_PENDING_WARNINGS_PER_RUN,
    LoopDetectionMiddleware,
    _hash_tool_calls,
)


def _make_runtime(thread_id="test-thread", run_id="test-run"):
    """Build a minimal Runtime mock with context."""
    runtime = MagicMock()
    runtime.context = {"thread_id": thread_id, "run_id": run_id}
    return runtime


def _pending_key(thread_id="test-thread", run_id="test-run"):
    return (thread_id, run_id)


def _scope_key(thread_id="test-thread", run_id="test-run"):
    return (thread_id, run_id)


def _make_request(messages, runtime):
    """Build a minimal ModelRequest stand-in for wrap_model_call tests."""
    request = MagicMock()
    request.messages = list(messages)
    request.runtime = runtime
    request.override = lambda **updates: _override_request(request, updates)
    return request


def _override_request(request, updates):
    """Mimic ModelRequest.override(): return a copy with fields replaced."""
    new = MagicMock()
    new.messages = updates.get("messages", request.messages)
    new.runtime = updates.get("runtime", request.runtime)
    new.override = lambda **u: _override_request(new, u)
    return new


def _capture_handler():
    """Build a sync handler that records the request it was called with."""
    captured: list = []

    def handler(req):
        captured.append(req)
        return AIMessage(content="answer")

    return captured, handler


class _CapturingFakeMessagesListChatModel(FakeMessagesListChatModel):
    """Fake chat model that records each model request's messages."""

    _seen_messages: list[list[Any]] = PrivateAttr(default_factory=list)

    @property
    def seen_messages(self) -> list[list[Any]]:
        return self._seen_messages

    def bind_tools(
        self,
        tools: Any,
        *,
        tool_choice: Any = None,
        **kwargs: Any,
    ) -> Runnable:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._seen_messages.append(list(messages))
        return super()._generate(
            messages,
            stop=stop,
            run_manager=run_manager,
            **kwargs,
        )


def _make_state(tool_calls=None, content=""):
    """Build a minimal AgentState dict with an AIMessage.

    Deep-copies *content* when it is mutable (e.g. list) so that
    successive calls never share the same object reference.
    """
    safe_content = copy.deepcopy(content) if isinstance(content, list) else content
    msg = AIMessage(content=safe_content, tool_calls=tool_calls or [])
    return {"messages": [msg]}


def _bash_call(cmd="ls"):
    return {"name": "bash", "id": f"call_{cmd}", "args": {"command": cmd}}


def _named_call(name, value):
    return {"name": name, "id": f"call_{name}_{value}", "args": {"value": value}}


class TestCycleDetection:
    """Layer 3: short repeating tool-name cycles with varying arguments."""

    @staticmethod
    def _mw(**kwargs):
        # Small budgets keep the sequences short: warn at 6 calls, stop at 8.
        return LoopDetectionMiddleware(cycle_warn_calls=6, cycle_hard_calls=8, **kwargs)

    def test_detect_cycle_helper(self):
        detect = LoopDetectionMiddleware._detect_cycle
        a, b, c = ("a",), ("b",), ("c",)
        assert detect([], 2, 4, 6) is None
        assert detect([a, b], 2, 4, 2) is None
        assert detect([a, b] * 2, 2, 4, 2) == ((a, b), 4)
        assert detect([a, b] * 2, 2, 4, 6) is None
        assert detect([a, b] * 3, 2, 4, 6) == ((a, b), 6)
        assert detect([a, b, a, c, a, b], 2, 4, 6) is None
        # A budget of 7 responses needs 9 to match a three-response cycle.
        assert detect([a, b, c] * 2 + [a], 2, 4, 7) is None
        assert detect([a, b, c] * 3, 2, 4, 7) == ((a, b, c), 9)
        assert detect([("a", "b")] * 12, 2, 4, 6) is None

    def test_cycle_key_matches_rotations(self):
        key = LoopDetectionMiddleware._cycle_key
        a, b, c = ("a",), ("b", "c"), ("d",)
        assert key((a, b)) == key((b, a))
        assert key((a, b, c)) == key((b, c, a)) == key((c, a, b))
        assert key((a, b, c)) != key((a, c, b))

    def test_default_cycle_hard_stop_is_disabled(self):
        mw = LoopDetectionMiddleware()
        assert mw.cycle_warn_calls == mw.tool_freq_warn
        assert mw.cycle_hard_calls is None
        assert mw.release_policy_parameters()["cycle_hard_calls"] is None
        # The name history is sized from the warning budget when the stop is off.
        assert mw._cycle_window == max(mw.cycle_warn_calls + mw.cycle_max_len, 2 * mw.cycle_max_len)

    @pytest.mark.parametrize("budgets", [{}, {"cycle_warn_calls": 6, "cycle_hard_calls": 8}], ids=["default", "small"])
    def test_single_parallel_batch_does_not_trigger_cycle(self, budgets):
        mw = LoopDetectionMiddleware(**budgets)
        calls = [_named_call(name, i) for i in range(25) for name in ("get_record", "set_label")]

        assert mw._apply(_make_state(tool_calls=calls), _make_runtime()) is None
        assert not mw._pending_warnings.get(_pending_key())

    def test_response_without_tools_breaks_cycle(self):
        mw = self._mw()
        runtime = _make_runtime()
        for i, name in enumerate(["a", "b", "a", None, "b", "a", "b"]):
            calls = [_named_call(name, i)] if name else []
            assert mw._apply(_make_state(tool_calls=calls), runtime) is None
        assert not mw._pending_warnings.get(_pending_key())

    @pytest.mark.parametrize("batches", [(("web_search",), ("web_fetch",)), (("a", "b"), ("c", "d"))])
    def test_cycle_budgets_count_responses(self, batches):
        mw = self._mw()
        runtime = _make_runtime()
        for i, batch in enumerate(batches * 4, start=1):
            state = _make_state(tool_calls=[_named_call(name, i) for name in batch])
            decision = mw._track_and_check(state, runtime)
            if i in (6, 8):
                assert decision.detection_layer == "tool_cycle"
                assert decision.action == ("warn" if i == 6 else "hard_stop")
                assert decision.count == decision.threshold == i
            else:
                assert decision is None

    def test_permuted_parallel_batch_order_does_not_trigger_cycle(self):
        mw = LoopDetectionMiddleware(cycle_hard_calls=50)
        runtime = _make_runtime()
        batches = (("get_record", "get_label"), ("get_label", "get_record"))
        for i in range(mw.cycle_hard_calls + 10):
            batch = batches[i % 2]
            state = _make_state(tool_calls=[_named_call(name, i) for name in batch])
            assert mw._apply(state, runtime) is None
        assert not mw._pending_warnings.get(_pending_key())
        assert mw.consume_stop_reason("test-run") is None

    @pytest.mark.parametrize(
        "sequence",
        [
            (("a", "b"), ("c",)) * 4,
            (("a", "b"), ("c",), ("b", "a"), ("c",)) * 2,
        ],
        ids=["same-order", "permuted-order"],
    )
    def test_alternating_distinct_batches_still_triggers_cycle(self, sequence):
        mw = self._mw()
        runtime = _make_runtime()
        for i, batch in enumerate(sequence, start=1):
            state = _make_state(tool_calls=[_named_call(name, i) for name in batch])
            decision = mw._track_and_check(state, runtime)
            if i == 6:
                assert decision is not None
                assert decision.detection_layer == "tool_cycle"
                assert decision.action == "warn"
                assert decision.count == decision.threshold == 6
                assert "[a, b]→c" in decision.message
            elif i == 8:
                assert decision is not None
                assert decision.detection_layer == "tool_cycle"
                assert decision.action == "hard_stop"
                assert decision.count == decision.threshold == 8
            else:
                assert decision is None

    def test_one_tool_batch_size_changes_do_not_trigger_cycle(self):
        mw = self._mw()
        runtime = _make_runtime()
        for i, batch in enumerate((("a", "a"), ("a",)) * 8, start=1):
            state = _make_state(tool_calls=[_named_call(name, f"{i}_{j}") for j, name in enumerate(batch)])
            decision = mw._track_and_check(state, runtime)
            assert decision is None or decision.detection_layer != "tool_cycle"

    def test_duplicate_tool_names_in_batch_stay_distinct(self):
        mw = self._mw()
        runtime = _make_runtime()
        for i, batch in enumerate((("a", "a", "b"), ("a", "b")) * 4, start=1):
            state = _make_state(tool_calls=[_named_call(name, f"{i}_{j}") for j, name in enumerate(batch)])
            decision = mw._track_and_check(state, runtime)
            if i == 6:
                assert decision is not None
                assert decision.detection_layer == "tool_cycle"
                assert decision.action == "warn"
                assert decision.count == decision.threshold == 6
                assert "[a, a, b]→[a, b]" in decision.message
            elif i == 8:
                assert decision is not None
                assert decision.detection_layer == "tool_cycle"
                assert decision.action == "hard_stop"
                assert decision.count == decision.threshold == 8
            else:
                assert decision is None

    def test_explicit_cycle_hard_calls_still_hard_stops(self):
        # Alternating two tools keeps each under Layer 2's per-tool count.
        # The cycle hard stop is opt-in and still fires at the configured budget.
        mw = LoopDetectionMiddleware(cycle_hard_calls=50)
        runtime = _make_runtime()
        result = None
        for i, name in enumerate(["web_search", "web_fetch"] * 25):
            result = mw._apply(_make_state(tool_calls=[_named_call(name, i)]), runtime)
            if result is not None:
                break
        assert i == 49
        assert _HARD_STOP_MSG in result["messages"][0].content

    def test_alternating_research_topics_warn_once_and_never_hard_stop(self):
        """60 new-argument search/fetch responses warn once and never hard-stop by default."""
        mw = LoopDetectionMiddleware()
        runtime = _make_runtime()
        decisions: list = []
        track = mw._track_and_check

        def track_and_check(state, runtime):
            decision = track(state, runtime)
            decisions.append(decision)
            return decision

        mw._track_and_check = track_and_check
        for topic in range(30):
            search = {"name": "web_search", "id": f"call_web_search_{topic}", "args": {"query": f"topic {topic}"}}
            fetch = {"name": "web_fetch", "id": f"call_web_fetch_{topic}", "args": {"url": f"https://example.com/{topic}"}}
            for call in (search, fetch):
                assert mw._apply(_make_state(tool_calls=[call]), runtime) is None

        assert len(decisions) == 60
        assert all(decision is None or decision.action != "hard_stop" for decision in decisions)
        warnings = [decision for decision in decisions if decision is not None]
        assert len(warnings) == 1
        assert warnings[0].action == "warn"
        assert warnings[0].detection_layer == "tool_cycle"
        queued = mw._pending_warnings[_pending_key()]
        assert len(queued) == 1
        assert "web_search→web_fetch" in queued[0]

    def test_short_edit_test_loop_is_not_stopped_by_default(self):
        mw = LoopDetectionMiddleware()
        runtime = _make_runtime()
        for i in range(8):
            read = {"name": "read_file", "id": f"call_read_{i}", "args": {"path": f"/tmp/file_{i}.py"}}
            assert mw._apply(_make_state(tool_calls=[read]), runtime) is None
            assert mw._apply(_make_state(tool_calls=[_bash_call(f"pytest -k case_{i}")]), runtime) is None
        assert not mw._pending_warnings.get(_pending_key())

    def test_exact_warning_precedes_tool_cycle_on_the_same_response(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, cycle_warn_calls=6)
        runtime = _make_runtime()
        for i in range(6):
            # Only the fetch repeats its arguments. Its third call also completes the cycle.
            call = _named_call("web_search", i) if i % 2 == 0 else _named_call("web_fetch", "same")
            decision = mw._track_and_check(_make_state(tool_calls=[call]), runtime)
        assert decision is not None
        assert decision.detection_layer == "identical_call_set"
        assert decision.action == "warn"
        assert not mw._cycle_warned.get(_scope_key())

    def test_alternating_tools_queue_warning_at_budget(self):
        mw = self._mw()
        runtime = _make_runtime()
        sequence = ["web_search", "web_fetch"] * 3

        for i, name in enumerate(sequence[:-1]):
            assert mw._apply(_make_state(tool_calls=[_named_call(name, i)]), runtime) is None
        assert not mw._pending_warnings.get(_pending_key())

        result = mw._apply(_make_state(tool_calls=[_named_call(sequence[-1], len(sequence))]), runtime)
        assert result is None
        warning = mw._pending_warnings[_pending_key()][0]
        assert "LOOP DETECTED" in warning
        assert "6 model responses" in warning
        # The cycle warning names the alternation instead of reusing the
        # identical-call-set text.
        assert "web_search→web_fetch" in warning
        assert "repeating the same tool calls" not in warning

    def test_cycle_warning_queued_once(self):
        mw = LoopDetectionMiddleware(cycle_warn_calls=6, cycle_hard_calls=20)
        runtime = _make_runtime()
        for i, name in enumerate(["web_search", "web_fetch"] * 5):
            mw._apply(_make_state(tool_calls=[_named_call(name, i)]), runtime)
        assert len(mw._pending_warnings[_pending_key()]) == 1

    def test_alternating_tools_hard_stop_at_budget(self):
        mw = self._mw()
        runtime = _make_runtime()
        sequence = ["web_search", "web_fetch"] * 4

        for i, name in enumerate(sequence[:-1]):
            assert mw._apply(_make_state(tool_calls=[_named_call(name, i)]), runtime) is None

        result = mw._apply(_make_state(tool_calls=[_named_call(sequence[-1], len(sequence))]), runtime)
        assert result is not None
        msg = result["messages"][0]
        assert isinstance(msg, AIMessage)
        assert msg.tool_calls == []
        assert _HARD_STOP_MSG in msg.content

    def test_three_tool_cycle_hard_stops(self):
        mw = self._mw()
        runtime = _make_runtime()
        sequence = ["a", "b", "c"] * 3

        for i, name in enumerate(sequence[:-1]):
            assert mw._apply(_make_state(tool_calls=[_named_call(name, i)]), runtime) is None

        result = mw._apply(_make_state(tool_calls=[_named_call(sequence[-1], len(sequence))]), runtime)
        assert result is not None
        assert _HARD_STOP_MSG in result["messages"][0].content

    def test_mixed_pattern_does_not_trigger(self):
        mw = self._mw()
        runtime = _make_runtime()
        for i, name in enumerate(["a", "b", "a", "c", "a", "b"]):
            assert mw._apply(_make_state(tool_calls=[_named_call(name, i)]), runtime) is None
        assert not mw._pending_warnings.get(_pending_key())

    def test_cycle_state_is_scoped_by_run(self):
        mw = self._mw()
        run_a = _make_runtime(run_id="run-A")
        run_b = _make_runtime(run_id="run-B")
        for i, name in enumerate(["web_search", "web_fetch"] * 2):
            mw._apply(_make_state(tool_calls=[_named_call(name, i)]), run_a)
            mw._apply(_make_state(tool_calls=[_named_call(name, i)]), run_b)
        # Interleaving two runs must not stitch their names into one cycle.
        assert list(mw._cycle_name_history[_scope_key(run_id="run-A")]) == [("web_search",), ("web_fetch",)] * 2
        assert not mw._pending_warnings.get(_pending_key(run_id="run-A"))

    def test_cycle_state_cleared_on_eviction_and_reset(self):
        mw = self._mw(max_tracked_threads=1)
        mw._apply(_make_state(tool_calls=[_named_call("a", 0)]), _make_runtime("thread-0"))
        mw._apply(_make_state(tool_calls=[_named_call("a", 1)]), _make_runtime("thread-1"))
        assert _scope_key("thread-0") not in mw._cycle_name_history
        assert _scope_key("thread-1") in mw._cycle_name_history

        mw.reset("thread-1")
        assert _scope_key("thread-1") not in mw._cycle_name_history
        assert _scope_key("thread-1") not in mw._cycle_warned


class TestHashToolCalls:
    def test_same_calls_same_hash(self):
        a = _hash_tool_calls([_bash_call("ls")])
        b = _hash_tool_calls([_bash_call("ls")])
        assert a == b

    def test_different_calls_different_hash(self):
        a = _hash_tool_calls([_bash_call("ls")])
        b = _hash_tool_calls([_bash_call("pwd")])
        assert a != b

    def test_order_independent(self):
        a = _hash_tool_calls([_bash_call("ls"), {"name": "read_file", "args": {"path": "/tmp"}}])
        b = _hash_tool_calls([{"name": "read_file", "args": {"path": "/tmp"}}, _bash_call("ls")])
        assert a == b

    def test_empty_calls(self):
        h = _hash_tool_calls([])
        assert isinstance(h, str)
        assert len(h) > 0

    def test_stringified_dict_args_match_dict_args(self):
        dict_call = {
            "name": "read_file",
            "args": {"path": "/tmp/demo.py", "start_line": "1", "end_line": "150"},
        }
        string_call = {
            "name": "read_file",
            "args": '{"path":"/tmp/demo.py","start_line":"1","end_line":"150"}',
        }

        assert _hash_tool_calls([dict_call]) == _hash_tool_calls([string_call])

    def test_reversed_read_file_range_matches_forward_range(self):
        forward_call = {
            "name": "read_file",
            "args": {"path": "/tmp/demo.py", "start_line": 10, "end_line": 300},
        }
        reversed_call = {
            "name": "read_file",
            "args": {"path": "/tmp/demo.py", "start_line": 300, "end_line": 10},
        }

        assert _hash_tool_calls([forward_call]) == _hash_tool_calls([reversed_call])

    def test_non_finite_read_file_line_bound_does_not_crash(self):
        """A model-emitted ``1e999`` parses to ``float('inf')`` via ``json.loads``.

        ``int(float('inf'))`` raises ``OverflowError``, which the line-bound
        coercion must treat as an unusable value — falling back to the
        open-ended read key — instead of crashing ``after_model`` and the run.
        """
        inf_call = {
            "name": "read_file",
            "args": {"path": "/tmp/demo.py", "start_line": float("inf")},
        }
        open_ended_call = {"name": "read_file", "args": {"path": "/tmp/demo.py"}}

        assert _hash_tool_calls([inf_call]) == _hash_tool_calls([open_ended_call])

    def test_non_finite_end_line_does_not_crash(self):
        inf_call = {
            "name": "read_file",
            "args": {"path": "/tmp/demo.py", "end_line": float("inf")},
        }

        assert isinstance(_hash_tool_calls([inf_call]), str)

    def test_stringified_non_dict_args_do_not_crash(self):
        non_dict_json_call = {"name": "bash", "args": '"echo hello"'}
        plain_string_call = {"name": "bash", "args": "echo hello"}

        json_hash = _hash_tool_calls([non_dict_json_call])
        plain_hash = _hash_tool_calls([plain_string_call])

        assert isinstance(json_hash, str)
        assert isinstance(plain_hash, str)
        assert json_hash
        assert plain_hash

    def test_grep_pattern_affects_hash(self):
        grep_foo = {"name": "grep", "args": {"path": "/tmp", "pattern": "foo"}}
        grep_bar = {"name": "grep", "args": {"path": "/tmp", "pattern": "bar"}}

        assert _hash_tool_calls([grep_foo]) != _hash_tool_calls([grep_bar])

    def test_glob_pattern_affects_hash(self):
        glob_py = {"name": "glob", "args": {"path": "/tmp", "pattern": "*.py"}}
        glob_ts = {"name": "glob", "args": {"path": "/tmp", "pattern": "*.ts"}}

        assert _hash_tool_calls([glob_py]) != _hash_tool_calls([glob_ts])

    def test_write_file_content_affects_hash(self):
        v1 = {"name": "write_file", "args": {"path": "/tmp/a.py", "content": "v1"}}
        v2 = {"name": "write_file", "args": {"path": "/tmp/a.py", "content": "v2"}}
        assert _hash_tool_calls([v1]) != _hash_tool_calls([v2])

    def test_str_replace_content_affects_hash(self):
        a = {
            "name": "str_replace",
            "args": {"path": "/tmp/a.py", "old_str": "foo", "new_str": "bar"},
        }
        b = {
            "name": "str_replace",
            "args": {"path": "/tmp/a.py", "old_str": "foo", "new_str": "baz"},
        }
        assert _hash_tool_calls([a]) != _hash_tool_calls([b])


class TestReadFileRangeKey:
    """``read_file`` keys must separate paging progress from re-reading.

    Line ranges used to be quantized into 200-line buckets, which erased the
    offset inside a bucket: every read shorter than 200 lines collapsed onto its
    neighbours, so paging one file in 40-line chunks looked like five identical
    calls and tripped the hard stop — on reads ``read_file``'s own truncation
    notice tells the model to make.
    """

    @staticmethod
    def _read_call(path="/w/app.py", **range_args):
        return {"name": "read_file", "id": "call_read", "args": {"path": path, **range_args}}

    def test_adjacent_pages_are_distinct_calls(self):
        pages = [self._read_call(start_line=start, end_line=start + 39) for start in (1, 41, 81, 121, 161)]

        hashes = {_hash_tool_calls([page]) for page in pages}

        assert len(hashes) == len(pages)

    def test_paging_through_a_file_does_not_hard_stop(self):
        """Regression: five sequential 40-line reads used to force a final answer."""
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()

        for start in range(1, 401, 40):
            decision = mw._apply(_make_state(tool_calls=[self._read_call(start_line=start, end_line=start + 39)]), runtime)
            assert decision is None, f"read of lines {start}-{start + 39} was treated as a loop"
        assert mw.consume_stop_reason("test-run") is None

    def test_repeating_one_range_still_hard_stops(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()
        call = [self._read_call(start_line=1, end_line=40)]

        for _ in range(4):
            assert mw._apply(_make_state(tool_calls=call), runtime) is None
        hard_stop = mw._apply(_make_state(tool_calls=call), runtime)

        assert hard_stop is not None
        assert hard_stop["messages"][0].tool_calls == []
        assert mw.consume_stop_reason("test-run") == "loop_capped"

    def test_six_column_pages_on_one_line_are_distinct(self) -> None:
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()

        for column in (1, 50_000, 100_000, 150_000, 200_000, 250_000):
            call = self._read_call(start_line=12, end_line=12, start_column=column)
            assert mw._apply(_make_state(tool_calls=[call]), runtime) is None
        assert mw.consume_stop_reason("test-run") is None

    @pytest.mark.parametrize("column", [1, 50_000])
    def test_repeating_a_column_page_still_hard_stops(self, column: int) -> None:
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()
        first = self._read_call(start_line=12, end_line=12, **({} if column == 1 else {"start_column": column}))
        explicit = self._read_call(start_line=12, end_line=12, start_column=column)
        assert mw._apply(_make_state(tool_calls=[first]), runtime) is None
        for _ in range(3):
            assert mw._apply(_make_state(tool_calls=[explicit]), runtime) is None

        hard_stop = mw._apply(_make_state(tool_calls=[explicit]), runtime)
        assert hard_stop is not None
        assert hard_stop["messages"][0].tool_calls == []
        assert mw.consume_stop_reason("test-run") == "loop_capped"

    def test_rereading_the_same_page_counts_even_between_new_pages(self):
        """Interleaving fresh pages must not hide a repeated read: the window counts by key."""
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=3)
        runtime = _make_runtime()
        repeated = [self._read_call(start_line=1, end_line=40)]

        assert mw._apply(_make_state(tool_calls=repeated), runtime) is None
        assert mw._apply(_make_state(tool_calls=[self._read_call(start_line=41, end_line=80)]), runtime) is None
        assert mw._apply(_make_state(tool_calls=repeated), runtime) is None
        assert mw._apply(_make_state(tool_calls=[self._read_call(start_line=81, end_line=120)]), runtime) is None

        assert mw._apply(_make_state(tool_calls=repeated), runtime) is not None

    def test_omitted_end_line_matches_a_bare_read_of_the_same_file(self):
        """Both read to the last line, so they are one read written two ways."""
        open_ended = self._read_call(start_line=1)
        bare = self._read_call()

        assert _hash_tool_calls([open_ended]) == _hash_tool_calls([bare])

    def test_omitted_end_line_is_not_a_single_line_read(self):
        open_ended = self._read_call(start_line=10)
        single_line = self._read_call(start_line=10, end_line=10)

        assert _hash_tool_calls([open_ended]) != _hash_tool_calls([single_line])

    def test_line_bounds_are_clamped_to_the_first_line(self):
        assert _hash_tool_calls([self._read_call(start_line=0, end_line=40)]) == _hash_tool_calls([self._read_call(start_line=1, end_line=40)])

    def test_unparsable_end_line_reads_as_open_ended(self):
        """The tool rejects such a call anyway; the key must stay stable, not crash."""
        assert _hash_tool_calls([self._read_call(start_line=5, end_line="oops")]) == _hash_tool_calls([self._read_call(start_line=5)])

    def test_different_paths_stay_distinct(self):
        assert _hash_tool_calls([self._read_call(path="/w/a.py", start_line=1, end_line=40)]) != _hash_tool_calls([self._read_call(path="/w/b.py", start_line=1, end_line=40)])


class TestGenericToolKey:
    """Tools without a dedicated key rule must keep every argument that changes the call.

    Keying only the first salient field (``path``/``url``/``query``/...) collapsed
    distinct calls onto one key: paging a URL or a search, or rewriting one
    skill file with new content, hard-stopped on its fifth *distinct* call.
    Sandbox UI narration and spelling out an equivalent file-tool default
    do not make a call new.
    """

    @staticmethod
    def _call(tool_name, args):
        return {"name": tool_name, "id": f"call_{tool_name}", "args": args}

    @pytest.mark.parametrize(
        ("name", "first", "second"),
        [
            ("fetch", {"url": "https://example.com/doc", "start_index": 0}, {"url": "https://example.com/doc", "start_index": 5000}),
            ("search_issues", {"query": "is:open label:bug", "page": 1}, {"query": "is:open label:bug", "page": 2}),
            ("list_uploaded_files", {"query": "report"}, {"query": "report", "cursor": "next-page"}),
            ("skill_manage", {"action": "write_file", "name": "etl", "path": "scripts/run.py", "content": "v1"}, {"action": "write_file", "name": "etl", "path": "scripts/run.py", "content": "v2"}),
            ("grep", {"path": "/w", "pattern": "foo", "case_sensitive": False}, {"path": "/w", "pattern": "foo", "case_sensitive": True}),
        ],
    )
    def test_non_salient_args_affect_hash(self, name, first, second):
        assert _hash_tool_calls([self._call(name, first)]) != _hash_tool_calls([self._call(name, second)])

    @pytest.mark.parametrize(
        ("name", "args"),
        [
            ("bash", {"command": "make test"}),
            ("ls", {"path": "/w"}),
            ("glob", {"path": "/w", "pattern": "*.py"}),
            ("grep", {"path": "/w", "pattern": "foo"}),
            ("write_file", {"path": "/w/report", "content": "draft"}),
            ("str_replace", {"path": "/w/report", "old_str": "draft", "new_str": "final"}),
            ("str_replace", {"path": "/w/report", "edits": [{"old_str": "draft", "new_str": "final"}]}),
        ],
    )
    def test_sandbox_ui_narration_does_not_affect_hash(self, name, args):
        """Regression guard for #1905: rewording the narration must not dodge detection."""
        first = self._call(name, {**args, "description": "run it"})
        second = self._call(name, {**args, "description": "run it once more"})

        assert _hash_tool_calls([first]) == _hash_tool_calls([second])

    @pytest.mark.parametrize(
        ("name", "args", "flag"),
        [
            ("write_file", {"path": "/w/report", "content": "draft"}, "append"),
            ("str_replace", {"path": "/w/report", "old_str": "draft", "new_str": "final"}, "replace_all"),
        ],
    )
    def test_file_edit_flags_only_fold_explicit_false(self, name, args, flag):
        omitted = _hash_tool_calls([self._call(name, args)])
        explicit = self._call(name, {**args, flag: False, "description": "Save"})
        original = copy.deepcopy(explicit)
        assert _hash_tool_calls([explicit]) == omitted
        assert explicit == original
        assert _hash_tool_calls([self._call(name, {**args, "description": None})]) != omitted
        for value in (True, None, 0, "false"):
            assert _hash_tool_calls([self._call(name, {**args, flag: value})]) != omitted

    def test_batch_cannot_omit_an_illegal_replace_all_flag_from_its_key(self):
        args = {"path": "/w/report", "edits": [{"old_str": "draft", "new_str": "final"}]}
        valid = self._call("str_replace", args)
        invalid = self._call("str_replace", {**args, "replace_all": False})
        assert _hash_tool_calls([valid]) != _hash_tool_calls([invalid])

    @pytest.mark.parametrize(
        ("name", "args"),
        [
            ("update_agent", {}),
            ("setup_agent", {"soul": "You are helpful."}),
            ("create_issue", {"title": "Crash on start"}),
        ],
    )
    def test_description_payload_affects_hash(self, name, args):
        """``description`` is the operation's payload outside the sandbox narration tools."""
        first = self._call(name, {**args, "description": "Reviews pull requests."})
        second = self._call(name, {**args, "description": "Reviews pull requests and triages issues."})

        assert _hash_tool_calls([first]) != _hash_tool_calls([second])

    def test_description_only_agent_updates_do_not_hard_stop(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()

        for version in range(6):
            call = self._call("update_agent", {"description": f"Assistant v{version}"})
            assert mw._apply(_make_state(tool_calls=[call]), runtime) is None, f"update to v{version} was treated as a loop"
        assert mw.consume_stop_reason("test-run") is None

    def test_paging_a_url_does_not_hard_stop(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()

        for start in range(0, 50_000, 5_000):
            call = self._call("fetch", {"url": "https://example.com/doc", "max_length": 5_000, "start_index": start})
            assert mw._apply(_make_state(tool_calls=[call]), runtime) is None, f"page at start_index={start} was treated as a loop"
        assert mw.consume_stop_reason("test-run") is None

    def test_repeating_one_page_still_hard_stops(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()
        call = [self._call("fetch", {"url": "https://example.com/doc", "start_index": 5_000})]

        for _ in range(4):
            assert mw._apply(_make_state(tool_calls=call), runtime) is None
        hard_stop = mw._apply(_make_state(tool_calls=call), runtime)

        assert hard_stop is not None
        assert hard_stop["messages"][0].tool_calls == []
        assert mw.consume_stop_reason("test-run") == "loop_capped"


class TestLoopDetection:
    def test_no_tool_calls_returns_none(self):
        mw = LoopDetectionMiddleware()
        runtime = _make_runtime()
        state = {"messages": [AIMessage(content="hello")]}
        result = mw._apply(state, runtime)
        assert result is None

    def test_below_threshold_returns_none(self):
        mw = LoopDetectionMiddleware(warn_threshold=3)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        # First two identical calls — no warning
        for _ in range(2):
            result = mw._apply(_make_state(tool_calls=call), runtime)
            assert result is None

    def test_non_finite_line_bound_does_not_break_detection(self):
        """``after_model`` must survive a read_file call whose JSON args carry
        ``start_line: 1e999`` (parsed to ``float('inf')``): the middleware keeps
        tracking the call instead of raising ``OverflowError`` out of the hook.
        """
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()
        call = [{"name": "read_file", "id": "call_inf", "args": {"path": "/tmp/demo.py", "start_line": float("inf")}}]

        for _ in range(2):
            result = mw._apply(_make_state(tool_calls=call), runtime)
            assert result is None

        result = mw._apply(_make_state(tool_calls=call), runtime)
        assert result is None
        assert mw._pending_warnings[_pending_key()]
        assert "LOOP DETECTED" in mw._pending_warnings[_pending_key()][0]

    def test_warn_at_threshold_queues_but_does_not_mutate_state(self):
        """At warn threshold, ``after_model`` enqueues but returns None.

        Detection observes the just-emitted AIMessage(tool_calls=...). The
        tools node hasn't run yet, so injecting any non-tool message here
        would split the assistant's tool_calls from their ToolMessage
        responses and break OpenAI/Moonshot pairing. The warning is
        delivered later from ``wrap_model_call``.
        """
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        for _ in range(2):
            mw._apply(_make_state(tool_calls=call), runtime)

        # Third identical call triggers warning detection.
        result = mw._apply(_make_state(tool_calls=call), runtime)
        # Detection must not mutate state — the AIMessage with tool_calls is
        # left untouched so the tools node runs normally.
        assert result is None
        # ...but a warning is queued for the next model call.
        assert mw._pending_warnings[_pending_key()]
        assert "LOOP DETECTED" in mw._pending_warnings[_pending_key()][0]

    def test_warn_injected_at_next_model_call(self):
        """``wrap_model_call`` appends a HumanMessage(loop_warning) to the
        outgoing messages — *after* every existing message — so that the
        AIMessage(tool_calls=...) -> ToolMessage(...) pairing stays intact.
        """
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime = _make_runtime()
        call = [_bash_call("ls")]
        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime)

        # Build the messages the agent runtime would assemble for the next
        # turn: prior AIMessage(tool_calls), its ToolMessage responses, ...
        ai_msg = AIMessage(content="", tool_calls=call)
        tool_msg = ToolMessage(content="ok", tool_call_id=call[0]["id"], name="bash")
        request = _make_request([ai_msg, tool_msg], runtime)

        captured, handler = _capture_handler()
        mw.wrap_model_call(request, handler)

        sent = captured[0].messages
        # AIMessage and ToolMessage stay in order, untouched.
        assert sent[0] is ai_msg
        assert sent[1] is tool_msg
        # HumanMessage(warning) appears AFTER the ToolMessage — pairing intact.
        assert isinstance(sent[2], HumanMessage)
        assert sent[2].name == "loop_warning"
        assert "LOOP DETECTED" in sent[2].content

    def test_warn_queue_drained_after_injection(self):
        """A queued warning must be emitted exactly once per detection event."""
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime = _make_runtime()
        call = [_bash_call("ls")]
        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime)

        request = _make_request([AIMessage(content="hi")], runtime)
        captured, handler = _capture_handler()

        # First call: warning is appended.
        mw.wrap_model_call(request, handler)
        first = captured[0].messages
        assert any(isinstance(m, HumanMessage) for m in first)

        # Subsequent call without new detection: no warning re-emitted.
        request2 = _make_request([AIMessage(content="hi")], runtime)
        mw.wrap_model_call(request2, handler)
        second = captured[1].messages
        assert not any(isinstance(m, HumanMessage) for m in second)

    def test_warn_queue_scoped_by_run_id(self):
        """A warning queued for one run must not be injected into another run."""
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime_a = _make_runtime(run_id="run-A")
        runtime_b = _make_runtime(run_id="run-B")
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime_a)

        request_b = _make_request([AIMessage(content="hi")], runtime_b)
        captured, handler = _capture_handler()
        mw.wrap_model_call(request_b, handler)
        assert not any(isinstance(m, HumanMessage) for m in captured[0].messages)
        assert mw._pending_warnings.get(_pending_key(run_id="run-A"))

        request_a = _make_request([AIMessage(content="hi")], runtime_a)
        mw.wrap_model_call(request_a, handler)
        assert any(isinstance(message, HumanMessage) and message.name == "loop_warning" for message in captured[1].messages)

    def test_missing_run_id_uses_per_runtime_pending_scope(self):
        """When runtime.context has no ``run_id`` key at all, warning handling
        falls back to a key scoped to the LangGraph invocation instead of a
        shared literal like the old ``"default"``."""
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime = SimpleNamespace(
            context={"thread_id": "test-thread"},
            control=object(),
            execution_info=None,
        )
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime)

        fallback_run_id = mw._get_run_id(runtime)
        assert mw._pending_warnings.get(_pending_key(run_id=fallback_run_id))

        request = _make_request([AIMessage(content="hi")], runtime)
        captured, handler = _capture_handler()
        mw.wrap_model_call(request, handler)

        loop_warnings = [message for message in captured[0].messages if isinstance(message, HumanMessage) and message.name == "loop_warning"]
        assert len(loop_warnings) == 1
        assert "LOOP DETECTED" in loop_warnings[0].content
        assert not mw._pending_warnings.get(_pending_key(run_id=fallback_run_id))

    def test_missing_run_id_shares_scope_across_runtime_wrappers(self):
        """LangGraph replaces ``Runtime`` per node but preserves ``control``."""
        mw = LoopDetectionMiddleware()
        invocation_control = object()
        first_runtime = SimpleNamespace(
            context={"thread_id": "test-thread"},
            control=invocation_control,
            execution_info=None,
        )
        later_runtime = SimpleNamespace(
            context={"thread_id": "test-thread"},
            control=invocation_control,
            execution_info=None,
        )

        assert mw._get_run_id(first_runtime) == mw._get_run_id(later_runtime)

    def test_missing_run_id_fallback_survives_reused_object_address(self, monkeypatch):
        """A later invocation must not inherit a freed anchor's fallback key."""
        mw = LoopDetectionMiddleware()
        monkeypatch.setattr(loop_detection_module, "id", lambda _value: 42, raising=False)
        first_runtime = SimpleNamespace(
            context={"thread_id": "test-thread"},
            control=object(),
            execution_info=None,
        )
        first_run_id = mw._get_run_id(first_runtime)
        mw.after_agent({"messages": []}, first_runtime)
        assert not mw._fallback_run_ids

        later_runtime = SimpleNamespace(
            context={"thread_id": "test-thread"},
            control=object(),
            execution_info=None,
        )

        assert mw._get_run_id(later_runtime) != first_run_id

    def test_missing_run_id_fallback_map_is_bounded_on_abnormal_exits(self):
        mw = LoopDetectionMiddleware(max_tracked_threads=2)

        for _ in range(10):
            runtime = SimpleNamespace(
                context={"thread_id": "test-thread"},
                control=object(),
                execution_info=None,
            )
            mw._get_run_id(runtime)

        assert len(mw._fallback_run_ids) == mw._max_fallback_run_ids == 4

    def test_before_agent_preserves_pending_warning_for_sibling_run(self):
        """An overlapping run must not erase a warning owned by another run."""
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime_a = _make_runtime(run_id="run-A")
        runtime_b = _make_runtime(run_id="run-B")
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime_a)

        assert mw._pending_warnings.get(_pending_key(run_id="run-A"))
        mw.before_agent({"messages": []}, runtime_b)
        assert mw._pending_warnings.get(_pending_key(run_id="run-A"))

        request = _make_request([AIMessage(content="hi")], runtime_a)
        captured, handler = _capture_handler()
        mw.wrap_model_call(request, handler)
        loop_warnings = [message for message in captured[0].messages if isinstance(message, HumanMessage) and message.name == "loop_warning"]
        assert len(loop_warnings) == 1
        assert not mw._pending_warnings.get(_pending_key(run_id="run-A"))

    def test_after_agent_clears_current_run_pending_warnings(self):
        """Run cleanup should drop warnings that never reached wrap_model_call."""
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime)

        assert mw._pending_warnings.get(_pending_key())
        mw.after_agent({"messages": []}, runtime)
        assert not mw._pending_warnings.get(_pending_key())

    def test_multiple_pending_warnings_are_merged_into_one_message(self):
        """Edge-case drains should produce one loop_warning prompt message."""
        mw = LoopDetectionMiddleware()
        runtime = _make_runtime()
        mw._pending_warnings[_pending_key()] = ["first warning", "second warning", "first warning"]
        request = _make_request([AIMessage(content="hi")], runtime)
        captured, handler = _capture_handler()

        mw.wrap_model_call(request, handler)

        loop_warnings = [message for message in captured[0].messages if isinstance(message, HumanMessage) and message.name == "loop_warning"]
        assert len(loop_warnings) == 1
        assert loop_warnings[0].content == "first warning\n\nsecond warning"

    def test_warn_only_queued_once_per_hash(self):
        """Same hash repeated past the threshold should warn only once."""
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        # First two — no warning
        for _ in range(2):
            mw._apply(_make_state(tool_calls=call), runtime)

        # Third — warning queued
        mw._apply(_make_state(tool_calls=call), runtime)
        assert len(mw._pending_warnings[_pending_key()]) == 1

        # Fourth — already warned for this hash, no additional enqueue.
        mw._apply(_make_state(tool_calls=call), runtime)
        assert len(mw._pending_warnings[_pending_key()]) == 1

    def test_hard_stop_at_limit(self):
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=4)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime)

        # Fourth call triggers hard stop
        result = mw._apply(_make_state(tool_calls=call), runtime)
        assert result is not None
        msgs = result["messages"]
        assert len(msgs) == 1
        # Hard stop strips tool_calls
        assert isinstance(msgs[0], AIMessage)
        assert msgs[0].tool_calls == []
        assert _HARD_STOP_MSG in msgs[0].content

    def test_hard_stop_stamps_loop_capped_stop_reason(self):
        """#3875 Phase 2 (ggnnggez review): the loop hard-stop stamps
        ``loop_capped`` on ``consume_stop_reason`` so the executor can surface
        ``completed + loop_capped`` instead of a clean completion. Mirrors
        ``TokenBudgetMiddleware.consume_stop_reason``."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=4)
        runtime = _make_runtime()  # run_id="test-run"
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime)
        # Fourth call triggers the hard stop -> stamps loop_capped.
        hard_stop_result = mw._apply(_make_state(tool_calls=call), runtime)
        assert hard_stop_result is not None

        assert mw.consume_stop_reason("test-run") == "loop_capped"
        # Popped on read — a second read is None (no double-report on reuse).
        assert mw.consume_stop_reason("test-run") is None

    def test_warn_only_does_not_stamp_stop_reason(self):
        """Crossing the warn threshold (not the hard limit) keeps the run going
        and must NOT stamp ``loop_capped`` — the run is not capped."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=10)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        # Two identical calls cross warn (2) but not hard (10).
        mw._apply(_make_state(tool_calls=call), runtime)
        mw._apply(_make_state(tool_calls=call), runtime)

        assert mw.consume_stop_reason("test-run") is None

    def test_hard_stop_stamps_loop_capped_with_explicit_none_run_id(self):
        """Regression: a subagent whose ``run_id`` is genuinely ``None`` must
        still round-trip its ``loop_capped`` stop reason.

        ``SubagentExecutor`` sets ``context["run_id"] = self.run_id``
        unconditionally (no truthiness guard), so an embedded/TUI-dispatched
        subagent — whose ``run_id`` is never assigned per ``AGENTS.md``'s
        description of the embedded ``DeerFlowClient`` — runs with a context
        that legitimately carries ``run_id=None`` (the key is *present*, not
        absent). The executor later reads the reason back with the raw
        attribute: ``consume_stop_reason(self.run_id)``, i.e.
        ``consume_stop_reason(None)``. Before the fix, ``_get_run_id`` used a
        truthiness check (``if run_id:``) that collapsed this present-but-None
        state to the same literal ``"default"`` key used for a totally absent
        run_id, so the write (``self._stop_reason["default"] = "loop_capped"``)
        and this read (keyed by the raw ``None``) disagreed and the signal was
        silently lost. Mirrors ``TokenBudgetMiddleware``'s key-presence-based
        ``_get_run_id``, which does not have this bug."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=4)
        runtime = SimpleNamespace(context={"thread_id": "t", "run_id": None})
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime)
        hard_stop = mw._apply(_make_state(tool_calls=call), runtime)
        assert hard_stop is not None

        # Exactly what SubagentExecutor._consume_guard_stop_reason does:
        # consume_stop_reason(self.run_id), where self.run_id is the raw,
        # un-normalized (possibly-None) attribute value.
        assert mw.consume_stop_reason(None) == "loop_capped"
        # Popped on read — a second read is None (no double-report on reuse).
        assert mw.consume_stop_reason(None) is None

    def test_different_calls_dont_trigger(self):
        mw = LoopDetectionMiddleware(warn_threshold=2)
        runtime = _make_runtime()

        # Each call is different
        for i in range(10):
            result = mw._apply(_make_state(tool_calls=[_bash_call(f"cmd_{i}")]), runtime)
            assert result is None

    def test_window_sliding(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, window_size=5)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        # Fill with 2 identical calls
        mw._apply(_make_state(tool_calls=call), runtime)
        mw._apply(_make_state(tool_calls=call), runtime)

        # Push them out of the window with different calls
        for i in range(5):
            mw._apply(_make_state(tool_calls=[_bash_call(f"other_{i}")]), runtime)

        # Now the original call should be fresh again — no warning
        result = mw._apply(_make_state(tool_calls=call), runtime)
        assert result is None

    def test_reset_clears_state(self):
        mw = LoopDetectionMiddleware(warn_threshold=2)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        mw._apply(_make_state(tool_calls=call), runtime)
        mw._apply(_make_state(tool_calls=call), runtime)

        # Would trigger warning, but reset first
        mw.reset()
        result = mw._apply(_make_state(tool_calls=call), runtime)
        assert result is None
        assert not mw._pending_warnings.get(_pending_key())

    def test_non_ai_message_ignored(self):
        mw = LoopDetectionMiddleware()
        runtime = _make_runtime()
        state = {"messages": [SystemMessage(content="hello")]}
        result = mw._apply(state, runtime)
        assert result is None

    def test_empty_messages_ignored(self):
        mw = LoopDetectionMiddleware()
        runtime = _make_runtime()
        result = mw._apply({"messages": []}, runtime)
        assert result is None

    def test_thread_id_from_runtime_context(self):
        """Thread ID should come from runtime.context, not state."""
        mw = LoopDetectionMiddleware(warn_threshold=2)
        runtime_a = _make_runtime("thread-A")
        runtime_b = _make_runtime("thread-B")
        call = [_bash_call("ls")]

        # One call on thread A
        mw._apply(_make_state(tool_calls=call), runtime_a)
        # One call on thread B
        mw._apply(_make_state(tool_calls=call), runtime_b)

        # Second call on thread A — queues warning under thread-A only.
        mw._apply(_make_state(tool_calls=call), runtime_a)
        assert mw._pending_warnings.get(_pending_key("thread-A"))
        assert "LOOP DETECTED" in mw._pending_warnings[_pending_key("thread-A")][0]
        assert not mw._pending_warnings.get(_pending_key("thread-B"))

        # Second call on thread B — independent queue.
        mw._apply(_make_state(tool_calls=call), runtime_b)
        assert mw._pending_warnings.get(_pending_key("thread-B"))
        assert "LOOP DETECTED" in mw._pending_warnings[_pending_key("thread-B")][0]

    def test_lru_eviction(self):
        """Old threads should be evicted when max_tracked_threads is exceeded."""
        mw = LoopDetectionMiddleware(warn_threshold=2, max_tracked_threads=3)
        call = [_bash_call("ls")]

        # Fill up 3 threads
        for i in range(3):
            runtime = _make_runtime(f"thread-{i}")
            mw._apply(_make_state(tool_calls=call), runtime)

        # Add a 4th thread — should evict thread-0
        runtime_new = _make_runtime("thread-new")
        mw._apply(_make_state(tool_calls=call), runtime_new)

        assert _scope_key("thread-0") not in mw._history
        assert _scope_key("thread-0") not in mw._tool_name_history
        assert _scope_key("thread-new") in mw._history
        assert len(mw._history) == 3

    def test_warned_hashes_are_pruned_to_sliding_window(self):
        """A long-lived thread should not keep every historical warned hash."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=100, window_size=4)
        runtime = _make_runtime()

        for i in range(12):
            call = [_bash_call(f"cmd_{i}")]
            mw._apply(_make_state(tool_calls=call), runtime)
            mw._apply(_make_state(tool_calls=call), runtime)

        assert len(mw._history[_scope_key()]) <= 4
        assert set(mw._warned[_scope_key()]).issubset({entry.key for entry in mw._history[_scope_key()]})
        assert len(mw._warned[_scope_key()]) <= 4

    def test_pending_warning_keys_are_capped(self):
        """Abnormal same-thread runs cannot grow pending-warning keys forever."""
        mw = LoopDetectionMiddleware(warn_threshold=2, max_tracked_threads=2)

        for i in range(10):
            runtime = _make_runtime(thread_id="same-thread", run_id=f"run-{i}")
            mw._queue_pending_warning(runtime, f"warning-{i}")

        assert len(mw._pending_warnings) == mw._max_pending_warning_keys
        assert len(mw._pending_warning_touch_order) == mw._max_pending_warning_keys
        assert _pending_key("same-thread", "run-9") in mw._pending_warnings

    def test_pending_warning_list_is_capped_and_deduped(self):
        """One run cannot accumulate an unbounded warning list."""
        mw = LoopDetectionMiddleware()
        runtime = _make_runtime()

        for i in range(_MAX_PENDING_WARNINGS_PER_RUN + 4):
            mw._queue_pending_warning(runtime, f"warning-{i}")
        mw._queue_pending_warning(runtime, f"warning-{_MAX_PENDING_WARNINGS_PER_RUN + 3}")

        warnings = mw._pending_warnings[_pending_key()]
        assert len(warnings) == _MAX_PENDING_WARNINGS_PER_RUN
        assert warnings == [f"warning-{i}" for i in range(4, _MAX_PENDING_WARNINGS_PER_RUN + 4)]

    def test_pending_warning_touch_order_cleared_with_pending_key(self):
        mw = LoopDetectionMiddleware()
        runtime = _make_runtime()
        mw._queue_pending_warning(runtime, "warning")

        mw.after_agent({"messages": []}, runtime)

        assert mw._pending_warnings == {}
        assert mw._pending_warning_touch_order == OrderedDict()

    def test_thread_safe_mutations(self):
        """Verify lock is used for mutations (basic structural test)."""
        mw = LoopDetectionMiddleware()
        # The middleware should have a lock attribute
        assert hasattr(mw, "_lock")
        assert isinstance(mw._lock, type(mw._lock))

    def test_fallback_thread_id_when_missing(self):
        """When runtime context has no thread_id, should use 'default'."""
        mw = LoopDetectionMiddleware(warn_threshold=2)
        runtime = SimpleNamespace(context={}, control=object(), execution_info=None)
        call = [_bash_call("ls")]

        mw._apply(_make_state(tool_calls=call), runtime)
        assert ("default", mw._get_run_id(runtime)) in mw._history


class TestRunScopedTracking:
    def test_identical_call_history_isolated_between_runs_on_same_thread(self):
        """Separate user runs on a cached graph must not share repeat counts."""
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=3,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        first_run = _make_runtime("shared-thread", "run-1")
        second_run = _make_runtime("shared-thread", "run-2")
        state = _make_state(tool_calls=[_bash_call("pwd")])

        assert mw._apply(state, first_run) is None
        mw.after_agent({"messages": []}, first_run)
        assert mw._apply(state, second_run) is None

        assert not mw._pending_warnings.get(_pending_key("shared-thread", "run-2"))
        assert mw._history[_scope_key("shared-thread", "run-1")] == mw._history[_scope_key("shared-thread", "run-2")]
        assert len(mw._history[_scope_key("shared-thread", "run-1")]) == 1

    def test_same_run_accumulates_across_agent_hook_cycles_for_goal_continuation(self):
        """One Gateway run may re-enter the graph for hidden goal continuations."""
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=10,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        runtime = _make_runtime("goal-thread", "goal-run")
        state = _make_state(tool_calls=[_bash_call("pwd")])

        assert mw._apply(state, runtime) is None
        mw.after_agent({"messages": []}, runtime)
        assert mw._apply(state, runtime) is None

        assert mw._pending_warnings.get(_pending_key("goal-thread", "goal-run"))
        assert len(mw._history[_scope_key("goal-thread", "goal-run")]) == 2

    def test_tool_frequency_history_isolated_between_runs_on_same_thread(self):
        mw = LoopDetectionMiddleware(
            warn_threshold=100,
            hard_limit=200,
            tool_freq_warn=2,
            tool_freq_hard_limit=3,
        )
        first_run = _make_runtime("shared-thread", "run-1")
        second_run = _make_runtime("shared-thread", "run-2")

        assert mw._apply(_make_state(tool_calls=[_bash_call("first")]), first_run) is None
        mw.after_agent({"messages": []}, first_run)
        assert mw._apply(_make_state(tool_calls=[_bash_call("second")]), second_run) is None

        assert not mw._pending_warnings.get(_pending_key("shared-thread", "run-2"))
        assert mw._tool_name_counter[_scope_key("shared-thread", "run-1")]["bash"] == 1
        assert mw._tool_name_counter[_scope_key("shared-thread", "run-2")]["bash"] == 1

    def test_warned_hash_is_run_scoped(self):
        """A warning in one run must not suppress the same warning in a later run."""
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=100,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        state = _make_state(tool_calls=[_bash_call("pwd")])

        for run_id in ("run-1", "run-2"):
            runtime = _make_runtime("shared-thread", run_id)
            assert mw._apply(state, runtime) is None
            assert mw._apply(state, runtime) is None
            assert mw._pending_warnings.get(_pending_key("shared-thread", run_id))
            mw.after_agent({"messages": []}, runtime)

        assert len(mw._warned[_scope_key("shared-thread", "run-1")]) == 1
        assert len(mw._warned[_scope_key("shared-thread", "run-2")]) == 1

    def test_reset_thread_clears_every_run_scope_and_preserves_other_threads(self):
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=100,
            tool_freq_warn=3,
            tool_freq_hard_limit=100,
        )
        target_runs = [
            _make_runtime("thread-A", "run-A1"),
            _make_runtime("thread-A", "run-A2"),
        ]
        other_run = _make_runtime("thread-B", "run-B1")
        state = _make_state(tool_calls=[_bash_call("pwd")])
        for runtime in [*target_runs, other_run]:
            mw._apply(state, runtime)
            mw._apply(state, runtime)

        mw.reset(thread_id="thread-A")

        expected_keys = {_scope_key("thread-B", "run-B1")}
        for mapping in (
            mw._history,
            mw._warned,
            mw._tool_name_history,
            mw._tool_name_counter,
            mw._tool_freq_reported,
            mw._pending_warnings,
            mw._pending_warning_touch_order,
        ):
            assert set(mapping) == expected_keys

    def test_reset_thread_clears_its_unconsumed_stop_reasons_only(self):
        mw = LoopDetectionMiddleware(
            warn_threshold=1,
            hard_limit=2,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        runtimes = [
            _make_runtime("thread-A", "run-A1"),
            _make_runtime("thread-A", "run-A2"),
            _make_runtime("thread-B", "run-B1"),
        ]
        state = _make_state(tool_calls=[_bash_call("pwd")])
        for runtime in runtimes:
            assert mw._apply(state, runtime) is None
            result = mw._apply(state, runtime)
            assert result is not None

        mw.reset(thread_id="thread-A")

        assert mw.consume_stop_reason("run-A1") is None
        assert mw.consume_stop_reason("run-A2") is None
        assert mw.consume_stop_reason("run-B1") == "loop_capped"

    def test_lru_evicts_one_run_scope_without_dropping_sibling_run_warning(self):
        mw = LoopDetectionMiddleware(
            warn_threshold=100,
            hard_limit=200,
            max_tracked_threads=2,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        run_1 = _make_runtime("shared-thread", "run-1")
        run_2 = _make_runtime("shared-thread", "run-2")
        run_3 = _make_runtime("shared-thread", "run-3")

        mw._apply(_make_state(tool_calls=[_bash_call("one")]), run_1)
        mw._queue_pending_warning(run_1, "run-1 warning")
        mw._apply(_make_state(tool_calls=[_bash_call("two")]), run_2)
        mw._queue_pending_warning(run_2, "run-2 warning")
        mw._apply(_make_state(tool_calls=[_bash_call("one-again")]), run_1)
        mw._apply(_make_state(tool_calls=[_bash_call("three")]), run_3)

        assert list(mw._history) == [
            _scope_key("shared-thread", "run-1"),
            _scope_key("shared-thread", "run-3"),
        ]
        assert _scope_key("shared-thread", "run-2") not in mw._tool_name_history
        assert _scope_key("shared-thread", "run-2") not in mw._tool_name_counter
        assert _pending_key("shared-thread", "run-1") in mw._pending_warnings
        assert _pending_key("shared-thread", "run-2") not in mw._pending_warnings


class TestLoopDetectionRunEvents:
    @staticmethod
    def _runtime_with_journal(journal):
        runtime = _make_runtime()
        runtime.context["__run_journal"] = journal
        return runtime

    def test_identical_call_warning_records_once_without_arguments(self):
        journal = MagicMock()
        runtime = self._runtime_with_journal(journal)
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=10,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        call = [_bash_call("SUPER_SECRET_COMMAND")]

        # The second identical call reaches the warning threshold.
        for _ in range(2):
            assert mw._apply(_make_state(tool_calls=call), runtime) is None

        # A subsequent occurrence must not duplicate the warning event.
        assert mw._apply(_make_state(tool_calls=call), runtime) is None

        journal.record_middleware.assert_called_once()
        recorded = journal.record_middleware.call_args

        assert recorded.kwargs["tag"] == "loop_detection"
        assert recorded.kwargs["name"] == "LoopDetectionMiddleware"
        assert recorded.kwargs["hook"] == "after_model"
        assert recorded.kwargs["action"] == "warn"
        assert recorded.kwargs["changes"] == {
            "is_subagent": False,
            "agent_id": None,
            "detection_layer": "identical_call_set",
            "tool_names": ["bash"],
            "count": 2,
            "threshold": 2,
        }

        # Tool arguments and argument-derived values must not be persisted.
        assert "SUPER_SECRET_COMMAND" not in repr(recorded)
        assert "args" not in recorded.kwargs["changes"]

    def test_narrow_subagent_recorder_key_records_without_shared_journal(self):
        recorder = MagicMock()
        runtime = _make_runtime()
        runtime.context["__run_loop_detection_recorder"] = recorder
        runtime.context["agent_id"] = "general-purpose"
        assert "__run_journal" not in runtime.context
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=10,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        call = [_bash_call("ls")]

        assert mw._apply(_make_state(tool_calls=call), runtime) is None
        assert mw._apply(_make_state(tool_calls=call), runtime) is None

        recorder.record_middleware.assert_called_once()
        assert recorder.record_middleware.call_args.kwargs["action"] == "warn"
        assert recorder.record_middleware.call_args.kwargs["changes"]["is_subagent"] is True
        assert recorder.record_middleware.call_args.kwargs["changes"]["agent_id"] == "general-purpose"

    def test_lead_attribution_ignores_caller_supplied_subagent_fields(self):
        journal = MagicMock()
        runtime = self._runtime_with_journal(journal)
        runtime.context["is_subagent"] = True
        runtime.context["agent_id"] = "forged-agent"
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=10,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        call = [_bash_call("ls")]

        assert mw._apply(_make_state(tool_calls=call), runtime) is None
        assert mw._apply(_make_state(tool_calls=call), runtime) is None

        changes = journal.record_middleware.call_args.kwargs["changes"]
        assert changes["is_subagent"] is False
        assert changes["agent_id"] is None

    def test_identical_call_hard_stop_records_event(self):
        journal = MagicMock()
        runtime = self._runtime_with_journal(journal)
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=3,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        call = [_bash_call("ls")]

        for _ in range(2):
            assert mw._apply(_make_state(tool_calls=call), runtime) is None

        result = mw._apply(_make_state(tool_calls=call), runtime)

        assert result is not None
        assert result["messages"][0].tool_calls == []

        # One warning transition followed by one hard-stop transition.
        assert journal.record_middleware.call_count == 2
        recorded = journal.record_middleware.call_args_list[-1]

        assert recorded.kwargs["tag"] == "loop_detection"
        assert recorded.kwargs["action"] == "hard_stop"
        assert recorded.kwargs["changes"] == {
            "is_subagent": False,
            "agent_id": None,
            "detection_layer": "identical_call_set",
            "tool_names": ["bash"],
            "count": 3,
            "threshold": 3,
        }

    def test_journal_failure_warns_without_breaking_detection(self, caplog):
        journal = MagicMock()
        journal.record_middleware.side_effect = RuntimeError("db down")
        runtime = self._runtime_with_journal(journal)
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=10,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        call = [_bash_call("ls")]

        assert mw._apply(_make_state(tool_calls=call), runtime) is None

        with caplog.at_level("WARNING"):
            result = mw._apply(_make_state(tool_calls=call), runtime)

        assert result is None
        assert mw._pending_warnings[_pending_key()]
        assert "Failed to record middleware:loop_detection event" in caplog.text

    @pytest.mark.asyncio
    async def test_async_after_model_records_warning_event(self):
        journal = MagicMock()
        runtime = self._runtime_with_journal(journal)
        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=10,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        call = [_bash_call("ls")]

        assert await mw.aafter_model(_make_state(tool_calls=call), runtime) is None
        assert await mw.aafter_model(_make_state(tool_calls=call), runtime) is None

        journal.record_middleware.assert_called_once()
        assert journal.record_middleware.call_args.kwargs["action"] == "warn"


class TestLoopDetectionAgentGraphIntegration:
    def test_reused_agent_graph_without_run_id_gets_one_budget_per_invocation(self):
        """Library embedders may omit run_id while reusing one compiled graph."""

        @as_tool
        def bash(command: str) -> str:
            """Run a fake shell command."""
            return f"ran: {command}"

        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=3,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        model = _CapturingFakeMessagesListChatModel(
            responses=[
                AIMessage(content="", tool_calls=[{"name": "bash", "id": "run-1-a", "args": {"command": "pwd"}}]),
                AIMessage(content="", tool_calls=[{"name": "bash", "id": "run-1-b", "args": {"command": "pwd"}}]),
                AIMessage(content="first final answer"),
                AIMessage(content="", tool_calls=[{"name": "bash", "id": "run-2-a", "args": {"command": "pwd"}}]),
                AIMessage(content="", tool_calls=[{"name": "bash", "id": "run-2-b", "args": {"command": "pwd"}}]),
                AIMessage(content="second final answer"),
            ],
        )
        graph = create_agent(model=model, tools=[bash], middleware=[mw])
        shared_context = {"thread_id": "library-thread"}

        first = graph.invoke(
            {"messages": [("user", "where am I?")]},
            context=shared_context,
            config={"recursion_limit": 15},
        )
        second = graph.invoke(
            {"messages": [("user", "where am I now?")]},
            context=shared_context,
            config={"recursion_limit": 15},
        )

        assert first["messages"][-1].content == "first final answer"
        assert second["messages"][-1].content == "second final answer"
        loop_warnings_by_call = [[message for message in messages if isinstance(message, HumanMessage) and message.name == "loop_warning"] for messages in model.seen_messages]
        assert [len(warnings) for warnings in loop_warnings_by_call] == [0, 0, 1, 0, 0, 1]
        assert not mw._fallback_run_ids

    def test_reused_agent_graph_isolates_loop_history_between_runs(self):
        """A cached graph must give each new run a fresh loop-detection budget."""

        @as_tool
        def bash(command: str) -> str:
            """Run a fake shell command."""
            return f"ran: {command}"

        mw = LoopDetectionMiddleware(
            warn_threshold=2,
            hard_limit=3,
            tool_freq_warn=100,
            tool_freq_hard_limit=200,
        )
        model = _CapturingFakeMessagesListChatModel(
            responses=[
                AIMessage(content="", tool_calls=[{"name": "bash", "id": "run-1-call", "args": {"command": "pwd"}}]),
                AIMessage(content="first final answer"),
                AIMessage(content="", tool_calls=[{"name": "bash", "id": "run-2-call", "args": {"command": "pwd"}}]),
                AIMessage(content="second final answer"),
            ],
        )
        graph = create_agent(model=model, tools=[bash], middleware=[mw])

        first = graph.invoke(
            {"messages": [("user", "where am I?")]},
            context={"thread_id": "cached-thread", "run_id": "run-1"},
            config={"recursion_limit": 10},
        )
        second = graph.invoke(
            {"messages": [("user", "where am I now?")]},
            context={"thread_id": "cached-thread", "run_id": "run-2"},
            config={"recursion_limit": 10},
        )

        assert first["messages"][-1].content == "first final answer"
        assert second["messages"][-1].content == "second final answer"
        assert len(model.seen_messages) == 4
        assert not any(isinstance(message, HumanMessage) and message.name == "loop_warning" for request_messages in model.seen_messages for message in request_messages)
        assert set(mw._history) == {
            _scope_key("cached-thread", "run-1"),
            _scope_key("cached-thread", "run-2"),
        }

    @pytest.mark.parametrize("invoke_async", [False, True], ids=["sync", "async"])
    @pytest.mark.parametrize("failure", ["provider-error", "empty-response"])
    def test_loop_warning_survives_a_retried_model_call_in_real_agent_graph(self, failure, invoke_async):
        """LLMErrorHandlingMiddleware retries a failed call or an empty stop response by running the inner wraps again; the retry must still carry the warning."""
        from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
        from deerflow.config.app_config import AppConfig, LlmCallConfig
        from deerflow.config.sandbox_config import SandboxConfig

        class ProviderUnavailable(Exception):
            def __init__(self) -> None:
                super().__init__("503 Service Unavailable")
                self.status_code = 503
                self.response = SimpleNamespace(status_code=503, headers={})

        class FailsOnceOnWarning(_CapturingFakeMessagesListChatModel):
            _failed: bool = PrivateAttr(default=False)

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                if not self._failed and any(isinstance(message, HumanMessage) and message.name == "loop_warning" for message in messages):
                    self._failed = True
                    self._seen_messages.append(list(messages))
                    if failure == "empty-response":
                        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", response_metadata={"finish_reason": "stop"}))])
                    raise ProviderUnavailable()
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        @as_tool
        def bash(command: str) -> str:
            """Run a fake shell command."""
            return f"ran: {command}"

        repeated_calls = [[{"name": "bash", "id": f"call_ls_{i}", "args": {"command": "ls"}}] for i in range(3)]
        model = FailsOnceOnWarning(
            responses=[
                AIMessage(content="", tool_calls=repeated_calls[0]),
                AIMessage(content="", tool_calls=repeated_calls[1]),
                AIMessage(content="", tool_calls=repeated_calls[2]),
                AIMessage(content="final answer"),
            ],
        )
        app_config = AppConfig(
            sandbox=SandboxConfig(use="test"),
            llm_call=LlmCallConfig(retry_max_attempts=3, retry_base_delay_ms=0, retry_cap_delay_ms=0),
        )
        graph = create_agent(
            model=model,
            tools=[bash],
            middleware=[LLMErrorHandlingMiddleware(app_config=app_config), LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)],
        )

        invoke_args = ({"messages": [("user", "inspect the directory")]},)
        invoke_kwargs = {"context": {"thread_id": "retry-thread", "run_id": "retry-run"}, "config": {"recursion_limit": 20}}
        result = asyncio.run(graph.ainvoke(*invoke_args, **invoke_kwargs)) if invoke_async else graph.invoke(*invoke_args, **invoke_kwargs)

        # Three tool-calling requests, then the failed attempt and its retry.
        assert len(model.seen_messages) == 5
        has_warning = [any(isinstance(message, HumanMessage) and message.name == "loop_warning" for message in messages) for messages in model.seen_messages]
        assert has_warning == [False, False, False, True, True]
        assert result["messages"][-1].content == "final answer"

    def test_loop_warning_is_transient_in_real_agent_graph(self):
        """after_model queues the warning; wrap_model_call injects it request-only."""

        @as_tool
        def bash(command: str) -> str:
            """Run a fake shell command."""
            return f"ran: {command}"

        repeated_calls = [[{"name": "bash", "id": f"call_ls_{i}", "args": {"command": "ls"}}] for i in range(3)]
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        model = _CapturingFakeMessagesListChatModel(
            responses=[
                AIMessage(content="", tool_calls=repeated_calls[0]),
                AIMessage(content="", tool_calls=repeated_calls[1]),
                AIMessage(content="", tool_calls=repeated_calls[2]),
                AIMessage(content="final answer"),
            ],
        )
        graph = create_agent(model=model, tools=[bash], middleware=[mw])

        result = graph.invoke(
            {"messages": [("user", "inspect the directory")]},
            context={"thread_id": "integration-thread", "run_id": "integration-run"},
            config={"recursion_limit": 20},
        )

        assert len(model.seen_messages) == 4
        loop_warnings_by_call = [[message for message in messages if isinstance(message, HumanMessage) and message.name == "loop_warning"] for messages in model.seen_messages]
        assert loop_warnings_by_call[0] == []
        assert loop_warnings_by_call[1] == []
        assert loop_warnings_by_call[2] == []
        assert len(loop_warnings_by_call[3]) == 1
        assert "LOOP DETECTED" in loop_warnings_by_call[3][0].content

        fourth_request = model.seen_messages[3]
        assert isinstance(fourth_request[-2], ToolMessage)
        assert fourth_request[-2].tool_call_id == "call_ls_2"
        assert fourth_request[-1] is loop_warnings_by_call[3][0]

        persisted_loop_warnings = [message for message in result["messages"] if isinstance(message, HumanMessage) and message.name == "loop_warning"]
        assert persisted_loop_warnings == []
        assert result["messages"][-1].content == "final answer"
        assert mw._pending_warnings == {}
        assert mw._pending_warning_touch_order == OrderedDict()

    @pytest.mark.asyncio
    async def test_loop_warning_is_transient_in_async_agent_graph(self):
        """awrap_model_call injects loop_warning request-only in async graph runs."""

        @as_tool
        async def bash(command: str) -> str:
            """Run a fake shell command."""
            return f"ran: {command}"

        repeated_calls = [[{"name": "bash", "id": f"call_async_ls_{i}", "args": {"command": "ls"}}] for i in range(3)]
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        model = _CapturingFakeMessagesListChatModel(
            responses=[
                AIMessage(content="", tool_calls=repeated_calls[0]),
                AIMessage(content="", tool_calls=repeated_calls[1]),
                AIMessage(content="", tool_calls=repeated_calls[2]),
                AIMessage(content="async final answer"),
            ],
        )
        graph = create_agent(model=model, tools=[bash], middleware=[mw])

        result = await graph.ainvoke(
            {"messages": [("user", "inspect the directory asynchronously")]},
            context={"thread_id": "async-integration-thread", "run_id": "async-integration-run"},
            config={"recursion_limit": 20},
        )

        assert len(model.seen_messages) == 4
        loop_warnings_by_call = [[message for message in messages if isinstance(message, HumanMessage) and message.name == "loop_warning"] for messages in model.seen_messages]
        assert loop_warnings_by_call[0] == []
        assert loop_warnings_by_call[1] == []
        assert loop_warnings_by_call[2] == []
        assert len(loop_warnings_by_call[3]) == 1
        assert "LOOP DETECTED" in loop_warnings_by_call[3][0].content

        fourth_request = model.seen_messages[3]
        assert isinstance(fourth_request[-2], ToolMessage)
        assert fourth_request[-2].tool_call_id == "call_async_ls_2"
        assert fourth_request[-1] is loop_warnings_by_call[3][0]

        persisted_loop_warnings = [message for message in result["messages"] if isinstance(message, HumanMessage) and message.name == "loop_warning"]
        assert persisted_loop_warnings == []
        assert result["messages"][-1].content == "async final answer"
        assert mw._pending_warnings == {}
        assert mw._pending_warning_touch_order == OrderedDict()


class TestAppendText:
    """Unit tests for LoopDetectionMiddleware._append_text."""

    def test_none_content_returns_text(self):
        result = LoopDetectionMiddleware._append_text(None, "hello")
        assert result == "hello"

    def test_str_content_concatenates(self):
        result = LoopDetectionMiddleware._append_text("existing", "appended")
        assert result == "existing\n\nappended"

    def test_empty_str_content_concatenates(self):
        result = LoopDetectionMiddleware._append_text("", "appended")
        assert result == "\n\nappended"

    def test_list_content_appends_text_block(self):
        """List content (e.g. Anthropic thinking mode) should get a new text block."""
        content = [
            {"type": "thinking", "text": "Let me think..."},
            {"type": "text", "text": "Here is my answer"},
        ]
        result = LoopDetectionMiddleware._append_text(content, "stop msg")
        assert isinstance(result, list)
        assert len(result) == 3
        assert result[0] == content[0]
        assert result[1] == content[1]
        assert result[2] == {"type": "text", "text": "\n\nstop msg"}

    def test_empty_list_content_appends_text_block(self):
        result = LoopDetectionMiddleware._append_text([], "stop msg")
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0] == {"type": "text", "text": "\n\nstop msg"}

    def test_unexpected_type_coerced_to_str(self):
        """Unexpected content types should be coerced to str as a fallback."""
        result = LoopDetectionMiddleware._append_text(42, "stop msg")
        assert isinstance(result, str)
        assert result == "42\n\nstop msg"

    def test_list_content_not_mutated_in_place(self):
        """_append_text must not modify the original list."""
        original = [{"type": "text", "text": "hello"}]
        result = LoopDetectionMiddleware._append_text(original, "appended")
        assert len(original) == 1  # original unchanged
        assert len(result) == 2  # new list has the appended block


class TestHardStopWithListContent:
    """Regression tests: hard stop must not crash when AIMessage.content is a list."""

    def test_hard_stop_with_list_content(self):
        """Hard stop on list content should not raise TypeError (regression)."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=4)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        # Build state with list content (e.g. Anthropic thinking mode)
        list_content = [
            {"type": "thinking", "text": "Let me think..."},
            {"type": "text", "text": "I'll run ls"},
        ]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call, content=list_content), runtime)

        # Fourth call triggers hard stop — must not raise TypeError
        result = mw._apply(_make_state(tool_calls=call, content=list_content), runtime)
        assert result is not None
        msg = result["messages"][0]
        assert isinstance(msg, AIMessage)
        assert msg.tool_calls == []
        # Content should remain a list with the stop message appended
        assert isinstance(msg.content, list)
        assert len(msg.content) == 3
        assert msg.content[2]["type"] == "text"
        assert _HARD_STOP_MSG in msg.content[2]["text"]

    def test_hard_stop_drops_provider_tool_use_blocks(self):
        """A stripped call's Anthropic tool_use block must not outlive it in content."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=4)
        runtime = _make_runtime()
        call = [_bash_call("ls")]
        list_content = [
            {"type": "text", "text": "I'll run ls"},
            {"type": "tool_use", "id": "call_ls", "name": "bash", "input": {"command": "ls"}},
        ]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call, content=list_content), runtime)
        result = mw._apply(_make_state(tool_calls=call, content=list_content), runtime)

        msg = result["messages"][0]
        assert [block["type"] for block in msg.content] == ["text", "text"]
        assert _HARD_STOP_MSG in msg.content[-1]["text"]

    def test_hard_stop_with_none_content(self):
        """Hard stop on None content should produce a plain string."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=4)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call), runtime)

        # Fourth call with default empty-string content
        result = mw._apply(_make_state(tool_calls=call), runtime)
        assert result is not None
        msg = result["messages"][0]
        assert isinstance(msg.content, str)
        assert _HARD_STOP_MSG in msg.content

    def test_hard_stop_with_str_content(self):
        """Hard stop on str content should concatenate the stop message."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=4)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        for _ in range(3):
            mw._apply(_make_state(tool_calls=call, content="thinking..."), runtime)

        result = mw._apply(_make_state(tool_calls=call, content="thinking..."), runtime)
        assert result is not None
        msg = result["messages"][0]
        assert isinstance(msg.content, str)
        assert msg.content.startswith("thinking...")
        assert _HARD_STOP_MSG in msg.content

    def test_hard_stop_clears_raw_tool_call_metadata(self):
        """Forced-stop messages must not retain provider-level raw tool-call payloads."""
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=4)
        runtime = _make_runtime()
        call = [_bash_call("ls")]

        def _make_provider_state():
            return {
                "messages": [
                    AIMessage(
                        content="thinking...",
                        tool_calls=call,
                        additional_kwargs={
                            "tool_calls": [
                                {
                                    "id": "call_ls",
                                    "type": "function",
                                    "function": {"name": "bash", "arguments": '{"command":"ls"}'},
                                    "thought_signature": "sig-1",
                                }
                            ],
                            "function_call": {"name": "bash", "arguments": '{"command":"ls"}'},
                        },
                        response_metadata={"finish_reason": "tool_calls"},
                    )
                ]
            }

        for _ in range(3):
            mw._apply(_make_provider_state(), runtime)

        result = mw._apply(_make_provider_state(), runtime)
        assert result is not None
        msg = result["messages"][0]
        assert msg.tool_calls == []
        assert "tool_calls" not in msg.additional_kwargs
        assert "function_call" not in msg.additional_kwargs
        assert msg.response_metadata["finish_reason"] == "stop"


class TestToolFrequencyDetection:
    """Tool-name frequency is an observability metric, never a loop decision."""

    def _read_call(self, path):
        return {"name": "read_file", "id": f"call_read_{path}", "args": {"path": path}}

    def test_thresholds_are_observed_without_warning_or_stop(self, caplog):
        mw = LoopDetectionMiddleware(tool_freq_warn=3, tool_freq_hard_limit=5)
        runtime = _make_runtime()

        with caplog.at_level("INFO"):
            for i in range(6):
                result = mw._apply(
                    _make_state(tool_calls=[self._read_call(f"/file_{i}.py")]),
                    runtime,
                )
                assert result is None

        assert not mw._pending_warnings
        assert not mw._stop_reason
        assert mw._tool_name_counter[_scope_key()]["read_file"] == 6
        records = [record for record in caplog.records if record.message == "Tool frequency metric reached"]
        assert [(record.metric, record.threshold, record.action) for record in records] == [
            ("warn", 3, "observe_only"),
            ("hard_limit", 5, "observe_only"),
        ]

    def test_window_decay_rearms_each_metric(self, caplog):
        mw = LoopDetectionMiddleware(
            tool_freq_warn=2,
            tool_freq_hard_limit=3,
            window_size=4,
        )
        runtime = _make_runtime()

        with caplog.at_level("INFO"):
            sequence = [
                ("read_file", 0),
                ("read_file", 1),
                ("read_file", 2),
                ("bash", 0),
                ("bash", 1),
                ("bash", 2),
                ("bash", 3),
                ("read_file", 3),
                ("read_file", 4),
                ("read_file", 5),
            ]
            for name, value in sequence:
                call = self._read_call(f"/{value}.py") if name == "read_file" else _bash_call(str(value))
                assert mw._apply(_make_state(tool_calls=[call]), runtime) is None

        records = [record for record in caplog.records if record.message == "Tool frequency metric reached"]
        assert [(record.tool_name, record.metric) for record in records] == [
            ("read_file", "warn"),
            ("read_file", "hard_limit"),
            ("bash", "warn"),
            ("bash", "hard_limit"),
            ("read_file", "warn"),
            ("read_file", "hard_limit"),
        ]

    def test_different_tools_and_runs_are_isolated(self):
        mw = LoopDetectionMiddleware(tool_freq_warn=3, tool_freq_hard_limit=5)
        runtime_a = _make_runtime("thread-A", "run-A")
        runtime_b = _make_runtime("thread-B", "run-B")

        for i in range(2):
            assert mw._apply(_make_state(tool_calls=[self._read_call(f"/a_{i}.py")]), runtime_a) is None
            assert mw._apply(_make_state(tool_calls=[_bash_call(f"b_{i}")]), runtime_b) is None

        assert mw._tool_name_counter[_scope_key("thread-A", "run-A")]["read_file"] == 2
        assert mw._tool_name_counter[_scope_key("thread-B", "run-B")]["bash"] == 2
        assert _scope_key("thread-B", "run-B") not in mw._tool_name_counter or "read_file" not in mw._tool_name_counter[_scope_key("thread-B", "run-B")]

    def test_reset_and_lru_eviction_clear_metric_state(self):
        mw = LoopDetectionMiddleware(tool_freq_warn=2, tool_freq_hard_limit=3, max_tracked_threads=2)
        evicted = _make_runtime("evicted", "run")
        for i in range(2):
            mw._apply(_make_state(tool_calls=[self._read_call(f"/old_{i}.py")]), evicted)
        mw._apply(_make_state(tool_calls=[_bash_call("a")]), _make_runtime("a", "run"))
        mw._apply(_make_state(tool_calls=[_bash_call("b")]), _make_runtime("b", "run"))
        assert _scope_key("evicted", "run") not in mw._tool_freq_reported

        mw.reset(thread_id="a")
        assert _scope_key("a", "run") not in mw._tool_freq_reported
        mw.reset()
        assert not mw._tool_freq_reported

    def test_overrides_only_change_observation_thresholds(self, caplog):
        mw = LoopDetectionMiddleware(
            tool_freq_warn=2,
            tool_freq_hard_limit=3,
            tool_freq_overrides={"bash": (4, 6)},
        )
        runtime = _make_runtime()
        with caplog.at_level("INFO"):
            for i in range(6):
                assert mw._apply(_make_state(tool_calls=[_bash_call(f"cmd-{i}")]), runtime) is None
        records = [r for r in caplog.records if r.message == "Tool frequency metric reached"]
        assert [(r.metric, r.threshold) for r in records] == [("warn", 4), ("hard_limit", 6)]


class TestToolCallBatchDecisions:
    """Frequency accounting must not mask identical-call detection."""

    @staticmethod
    def _call(name, value):
        if name == "read_file":
            args = {"path": f"/{value}.py"}
        elif name == "bash":
            args = {"command": f"echo {value}"}
        else:
            args = {"value": value}
        return {"name": name, "id": f"call_{name}_{value}", "args": args}

    def test_batch_counts_all_tool_names_without_creating_decision(self, caplog):
        mw = LoopDetectionMiddleware(tool_freq_warn=2, tool_freq_hard_limit=3)
        runtime = _make_runtime()
        calls = [self._call("read_file", i) for i in range(3)] + [self._call("bash", i) for i in range(2)]

        with caplog.at_level("INFO"):
            decision = mw._track_and_check(_make_state(tool_calls=calls), runtime)

        assert decision is None
        assert list(mw._tool_name_history[_scope_key()]) == ["read_file"] * 3 + ["bash"] * 2
        assert dict(mw._tool_name_counter[_scope_key()]) == {"read_file": 3, "bash": 2}
        assert not mw._pending_warnings
        assert {record.tool_name for record in caplog.records if record.message == "Tool frequency metric reached"} == {"read_file", "bash"}

    def test_identical_call_detection_still_hard_stops(self):
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=3, tool_freq_warn=1, tool_freq_hard_limit=2)
        runtime = _make_runtime()
        calls = [self._call("read_file", 0)]
        mw._apply(_make_state(tool_calls=calls), runtime)
        mw._apply(_make_state(tool_calls=calls), runtime)

        result = mw._apply(_make_state(tool_calls=calls), runtime)

        assert result is not None
        assert mw.consume_stop_reason("test-run") == "loop_capped"

    def test_hash_warning_preserves_frequency_metrics(self, caplog):
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=10, tool_freq_warn=2, tool_freq_hard_limit=5)
        runtime = _make_runtime()
        calls = [self._call("read_file", 0)]
        assert mw._track_and_check(_make_state(tool_calls=calls), runtime) is None

        with caplog.at_level("INFO"):
            warning = mw._track_and_check(_make_state(tool_calls=calls), runtime)

        assert warning is not None and warning.detection_layer == "identical_call_set"
        assert mw._tool_name_counter[_scope_key()]["read_file"] == 2
        assert ("read_file", "warn") in mw._tool_freq_reported[_scope_key()]
        metric_records = [record for record in caplog.records if record.message == "Tool frequency metric reached"]
        assert [(record.tool_name, record.metric, record.threshold) for record in metric_records] == [
            ("read_file", "warn", 2),
        ]


class TestFromConfig:
    """Tests for LoopDetectionMiddleware.from_config — the sole validated construction path."""

    @staticmethod
    def _config(**kwargs):
        from deerflow.config.loop_detection_config import LoopDetectionConfig

        return LoopDetectionConfig(**kwargs)

    def test_scalar_fields_mapped(self):
        config = self._config(
            warn_threshold=4,
            hard_limit=8,
            window_size=15,
            max_tracked_threads=50,
            tool_freq_warn=20,
            tool_freq_hard_limit=40,
        )
        mw = LoopDetectionMiddleware.from_config(config)
        assert mw.warn_threshold == 4
        assert mw.hard_limit == 8
        assert mw.window_size == 15
        assert mw.max_tracked_threads == 50
        assert mw.tool_freq_warn == 20
        assert mw.tool_freq_hard_limit == 40

    def test_cycle_fields_mapped(self):
        config = self._config(cycle_min_len=3, cycle_max_len=6, cycle_warn_calls=100, cycle_hard_calls=200)
        mw = LoopDetectionMiddleware.from_config(config)
        assert mw.cycle_min_len == 3
        assert mw.cycle_max_len == 6
        assert mw.cycle_warn_calls == 100
        assert mw.cycle_hard_calls == 200

    def test_from_config_passes_disabled_cycle_hard_stop(self):
        config = self._config()
        assert config.cycle_hard_calls is None
        mw = LoopDetectionMiddleware.from_config(config)
        assert mw.cycle_hard_calls is None
        assert mw.release_policy_parameters()["cycle_hard_calls"] is None

    def test_overrides_converted_to_tuples(self):
        config = self._config(tool_freq_overrides={"bash": {"warn": 50, "hard_limit": 100}})
        mw = LoopDetectionMiddleware.from_config(config)
        assert mw._tool_freq_overrides == {"bash": (50, 100)}

    def test_empty_overrides(self):
        mw = LoopDetectionMiddleware.from_config(self._config())
        assert mw._tool_freq_overrides == {}

    def test_constructed_middleware_queues_loop_warning(self):
        mw = LoopDetectionMiddleware.from_config(self._config(warn_threshold=2, hard_limit=4))
        runtime = _make_runtime()
        call = [_bash_call("ls")]
        mw._apply(_make_state(tool_calls=call), runtime)
        result = mw._apply(_make_state(tool_calls=call), runtime)
        assert result is None
        queued = mw._pending_warnings.get(_pending_key(), [])
        assert queued
        assert "LOOP DETECTED" in queued[0]

    def test_freq_window_sized_to_hard_limit_under_defaults(self):
        """Regression for #4072: the Layer-2 frequency window must be >= the
        largest threshold, or the warn/hard branches are dead code. With the
        shipped defaults (window 20 < warn 30 < hard 50) the freq deque must be
        sized to 50, not 20."""
        mw = LoopDetectionMiddleware.from_config(self._config())
        assert mw._tool_freq_window >= mw.tool_freq_hard_limit
        assert mw._tool_freq_window >= mw.tool_freq_warn

    def test_freq_window_covers_largest_override_hard_limit(self):
        mw = LoopDetectionMiddleware.from_config(self._config(tool_freq_overrides={"bash": {"warn": 60, "hard_limit": 120}}))
        assert mw._tool_freq_window >= 120

    def test_tight_burst_records_metric_under_default_config(self, caplog):
        """The default frequency threshold is observable and never stops work."""
        mw = LoopDetectionMiddleware.from_config(self._config())
        runtime = _make_runtime()
        hard = mw.tool_freq_hard_limit  # 50 by default

        # Distinct args every call -> unique hashes -> Layer 1 (hash) never trips.
        with caplog.at_level("INFO"):
            for i in range(hard):
                result = mw._apply(_make_state(tool_calls=[_bash_call(f"cmd_{i}")]), runtime)
                assert result is None, f"frequency metric unexpectedly changed control flow at call {i}"

        records = [record for record in caplog.records if record.message == "Tool frequency metric reached"]
        assert [(record.metric, record.threshold, record.action) for record in records] == [
            ("warn", mw.tool_freq_warn, "observe_only"),
            ("hard_limit", hard, "observe_only"),
        ]
        assert mw.consume_stop_reason("test-run") is None


class TestWarningLetsAgentSaveResultsFirst:
    """F67: a warn-level loop message must not make a subagent drop the
    file it was asked to write. The warning asks for one last save through a
    file-writing tool before the final answer."""

    @staticmethod
    def _write_call(path="/mnt/user-data/workspace/out.md"):
        return {"name": "write_file", "id": "call_write", "args": {"path": path, "content": "partial results"}}

    @staticmethod
    def _read_call(path):
        return {"name": "read_file", "id": f"call_read_{path}", "args": {"path": path}}

    def test_hash_warning_asks_to_save_before_final_answer(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime = _make_runtime()
        for _ in range(3):
            mw._apply(_make_state(tool_calls=[_bash_call("ls")]), runtime)
        warning = mw._pending_warnings[_pending_key()][0]
        assert "LOOP DETECTED" in warning
        assert "Stop calling tools and produce your final answer now" not in warning
        assert "write_file" in warning
        assert warning.index("write what you have collected") < warning.index("produce your final answer")

    def test_save_call_after_hash_warning_is_not_stripped(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10)
        runtime = _make_runtime()
        for _ in range(3):
            mw._apply(_make_state(tool_calls=[_bash_call("ls")]), runtime)
        assert mw._pending_warnings[_pending_key()]
        # The follow-up write is a different tool and call set, so it reaches the tools node.
        assert mw._apply(_make_state(tool_calls=[self._write_call()]), runtime) is None

    def test_warning_allows_a_bounded_read_before_write_recovery(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=20)
        runtime = _make_runtime()
        for i in range(3):
            mw._apply(_make_state(tool_calls=[_bash_call("ls")]), runtime)
        warning = mw._pending_warnings[_pending_key()][0]
        assert "read-before-write" in warning
        assert "read the target file" in warning
        assert "retry the save once" in warning
        assert warning.index("retry the save once") < warning.index("produce your final answer")

    def test_looping_writer_requires_an_alternative_or_an_unsaved_result(self):
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=20)
        runtime = _make_runtime()
        for i in range(3):
            mw._apply(_make_state(tool_calls=[self._write_call("/out.md")]), runtime)
        warning = mw._pending_warnings[_pending_key()][0]
        assert "unless it is the looping tool" in warning
        assert "different available file-writing tool" in warning
        assert "Do not use a tool that this warning tells you to stop" in warning
        assert "include the collected results in your final answer" in warning
        assert "file was not saved" in warning

    def test_warning_asks_to_present_created_outputs_before_answering(self):
        # Told only to stop calling tools, agents skipped present_files for
        # outputs they had already created, so the run failed its delivery check.
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=20)
        runtime = _make_runtime()
        for i in range(3):
            mw._apply(_make_state(tool_calls=[_bash_call("ls")]), runtime)
        warning = mw._pending_warnings[_pending_key()][0]
        assert "If present_files is available" in warning
        assert "already created in /mnt/user-data/outputs" in warning
        present = warning.index("present_files call before answering, unless it is the looping tool")
        assert warning.index("retry the save once") < present < warning.index("produce your final answer")

    @pytest.mark.asyncio
    async def test_warned_agent_can_recover_an_existing_file_save_through_the_real_gate(self, tmp_path):
        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

        output = tmp_path / "out.md"
        output.write_text("previous attempt", encoding="utf-8")
        executed = []

        @as_tool
        def bash(command: str) -> str:
            """Return a deterministic research result without running a shell."""
            return "partial results"

        @as_tool
        def read_file(path: str) -> str:
            """Read the output from the previous attempt."""
            content = Path(path).read_text(encoding="utf-8")
            executed.append(("read", content))
            return content

        @as_tool
        def write_file(path: str, content: str) -> str:
            """Save the collected results."""
            Path(path).write_text(content, encoding="utf-8")
            executed.append(("write", content))
            return "saved"

        loop = LoopDetectionMiddleware(warn_threshold=3, hard_limit=10, tool_freq_warn=10, tool_freq_hard_limit=20)
        gate = ReadBeforeWriteMiddleware(content_reader=lambda _runtime, path: Path(path).read_text(encoding="utf-8"))
        calls = [dict(_bash_call("ls"), id=f"research_{i}") for i in range(3)]
        calls.extend([dict(self._write_call(str(output)), id="blocked_save"), self._read_call(str(output)), dict(self._write_call(str(output)), id="final_save")])
        model = _CapturingFakeMessagesListChatModel(responses=[*[AIMessage(content="", tool_calls=[call]) for call in calls], AIMessage(content="Saved partial results.")])
        graph = create_agent(model=model, tools=[bash, read_file, write_file], middleware=[gate, loop])
        result = await graph.ainvoke({"messages": [("user", f"Save your research to {output}.")]}, context={"thread_id": "save-thread", "run_id": "save-run"}, config={"recursion_limit": 30})

        warnings = [message for message in model.seen_messages[3] if isinstance(message, HumanMessage) and message.name == "loop_warning"]
        assert len(warnings) == 1 and "retry the save once" in warnings[0].content
        blocked = next(message for message in result["messages"] if isinstance(message, ToolMessage) and message.tool_call_id == "blocked_save")
        assert blocked.status == "error" and "deerflow_write_block" in blocked.additional_kwargs
        read = next(message for message in result["messages"] if isinstance(message, ToolMessage) and message.name == "read_file")
        assert read.additional_kwargs["deerflow_read_mark"]["path"] == str(output)
        assert executed == [("read", "previous attempt"), ("write", "partial results")]
        assert output.read_text(encoding="utf-8") == "partial results"
        assert result["messages"][-1].content == "Saved partial results."
        assert loop.consume_stop_reason("save-run") is None

    @pytest.mark.asyncio
    async def test_warned_agent_presents_created_outputs_before_answering(self):
        presented = []

        @as_tool
        def bash(command: str) -> str:
            """Build an output file without running a shell."""
            return "built"

        @as_tool
        def present_files(filepaths: list[str]) -> str:
            """Record the files presented to the user."""
            presented.extend(filepaths)
            return "presented"

        loop = LoopDetectionMiddleware(warn_threshold=3, hard_limit=20, tool_freq_warn=10, tool_freq_hard_limit=20)
        calls = [dict(_bash_call("python build.py"), id=f"build_{i}") for i in range(3)]
        calls.append({"name": "present_files", "id": "present", "args": {"filepaths": ["/mnt/user-data/outputs/report.docx"]}})
        model = _CapturingFakeMessagesListChatModel(responses=[*[AIMessage(content="", tool_calls=[call]) for call in calls], AIMessage(content="The report is ready.")])
        graph = create_agent(model=model, tools=[bash, present_files], middleware=[loop])
        result = await graph.ainvoke({"messages": [("user", "Build the report.")]}, context={"thread_id": "present-thread", "run_id": "present-run"}, config={"recursion_limit": 30})

        warnings = [message for message in model.seen_messages[3] if isinstance(message, HumanMessage) and message.name == "loop_warning"]
        assert len(warnings) == 1 and "present_files call before answering" in warnings[0].content
        assert presented == ["/mnt/user-data/outputs/report.docx"]
        assert result["messages"][-1].content == "The report is ready."
        assert loop.consume_stop_reason("present-run") is None

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("_HARD_STOP_MSG", "[FORCED STOP] Repeated tool calls exceeded the safety limit. Producing final answer with results collected so far."),
        ],
    )
    def test_hard_stop_message_unchanged(self, name, expected):
        message = getattr(loop_detection_module, name)
        assert message == expected
        assert loop_detection_module._WRAP_UP_INSTRUCTIONS not in message


class TestStagnationCycleAndJitterDetection:
    """Module B2 tests: period-k ping-pong cycles, argument-jitter stagnation, and edit-boundary error progress."""

    def test_pingpong_edit_test_same_error_warns_and_hard_stops_early(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        @as_tool
        def str_replace(path: str, old_str: str, new_str: str) -> str:
            """Apply edit."""
            return f"Updated {path}"

        @as_tool
        def bash(command: str) -> str:
            """Run tests."""
            raise RuntimeError("TypeError: unsupported operand\nExit Code: 1")

        responses = [
            AIMessage(content="", tool_calls=[{"id": f"e{i}", "name": "str_replace", "args": {"path": "/w/app.py", "old_str": "1" if i % 2 == 0 else "2", "new_str": "2" if i % 2 == 0 else "1"}}])
            if i % 2 == 0
            else AIMessage(content="", tool_calls=[{"id": f"b{i}", "name": "bash", "args": {"command": "pytest"}}])
            for i in range(10)
        ] + [AIMessage(content="Done.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
        graph = create_agent(model=model, tools=[str_replace, bash], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "Fix app.py")]}, context={"thread_id": "pp-t", "run_id": "pp-r"})

        assert mw.consume_stop_reason("pp-r") == "loop_capped"
        warnings = [m.content for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert any("alternating cycle" in str(w) and "TypeError" in str(w) for w in warnings)
        assert len(model.seen_messages) <= 7

    def test_jitter_bash_same_error_warns_and_hard_stops(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        @as_tool
        def bash(command: str) -> str:
            """Run tests."""
            raise RuntimeError("ModuleNotFoundError: No module named 'missing_pkg'\nExit Code: 2")

        cmds = [
            "pytest tests/test_a.py",
            "pytest tests/test_a.py -q",
            "pytest tests/test_a.py -v",
            "pytest tests/test_a.py -vv",
            "pytest tests/test_a.py -s",
            "pytest tests/test_a.py -x",
        ]
        responses = [AIMessage(content="", tool_calls=[{"id": f"c{i}", "name": "bash", "args": {"command": cmd}}]) for i, cmd in enumerate(cmds)] + [AIMessage(content="Done.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[bash], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "Run pytest")]}, context={"thread_id": "jit-t", "run_id": "jit-r"})

        assert mw.consume_stop_reason("jit-r") == "loop_capped"
        warnings = [m.content for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert any("argument-jitter" in str(w) and "ModuleNotFoundError" in str(w) for w in warnings)

    def test_iterative_debug_with_changing_error_class_across_edits_has_zero_false_positives(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        step = {"n": 0}

        @as_tool
        def bash(command: str) -> str:
            """Run tests."""
            step["n"] += 1
            if step["n"] == 1:
                raise RuntimeError("ImportError: cannot import Router\nExit Code: 1")
            if step["n"] == 2:
                raise RuntimeError("AssertionError: 404 != 200\nExit Code: 1")
            return "5 passed\nExit Code: 0"

        @as_tool
        def str_replace(path: str, old_str: str, new_str: str) -> str:
            """Edit code."""
            return f"Updated {path}"

        responses = [
            AIMessage(content="", tool_calls=[{"id": "b1", "name": "bash", "args": {"command": "pytest"}}]),
            AIMessage(content="", tool_calls=[{"id": "e1", "name": "str_replace", "args": {"path": "/w/api.py", "old_str": "a", "new_str": "b"}}]),
            AIMessage(content="", tool_calls=[{"id": "b2", "name": "bash", "args": {"command": "pytest"}}]),
            AIMessage(content="", tool_calls=[{"id": "e2", "name": "str_replace", "args": {"path": "/w/api.py", "old_str": "c", "new_str": "d"}}]),
            AIMessage(content="", tool_calls=[{"id": "b3", "name": "bash", "args": {"command": "pytest"}}]),
            AIMessage(content="All tests pass."),
        ]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[bash, str_replace], middleware=[ToolErrorHandlingMiddleware(), mw])
        result = graph.invoke({"messages": [("user", "Fix api.py")]}, context={"thread_id": "dbg-t", "run_id": "dbg-r"})

        assert result["messages"][-1].content == "All tests pass."
        assert mw.consume_stop_reason("dbg-r") is None
        warnings = [m for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert warnings == []

    def test_error_stagnation_catches_divergent_failing_commands_and_resets_after_write(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        @as_tool
        def str_replace(path: str, old_str: str, new_str: str) -> str:
            """Apply edit."""
            return f"Updated {path}"

        @as_tool
        def bash(command: str) -> str:
            """Run shell command."""
            raise RuntimeError("ModuleNotFoundError: No module named 'missing_corp_sdk'\nExit Code: 2")

        # 1. Unbroken syntactically disjoint commands (Jaccard = 0.0) hitting identical concrete error signature.
        cmds = ["ls -la", "env", "pip list", "which python", "python test_auth.py", "cat test_auth.py"]
        responses = [AIMessage(content="", tool_calls=[{"id": f"d{i}", "name": "bash", "args": {"command": cmd}}]) for i, cmd in enumerate(cmds)] + [AIMessage(content="Done.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware(jitter_warn_threshold=3, jitter_hard_limit=4)
        graph = create_agent(model=model, tools=[bash], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "Investigate test failure")]}, context={"thread_id": "errstag-t", "run_id": "errstag-r"})

        assert mw.consume_stop_reason("errstag-r") == "loop_capped"
        warnings = [m.content for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert any("ModuleNotFoundError" in str(w) for w in warnings)
        assert len(model.seen_messages) <= 5

        # 2. An intervening file write resets the mode-1 streak so 2 fails -> str_replace -> 2 fails emits no warning.
        reset_responses = [
            AIMessage(content="", tool_calls=[{"id": "rw0", "name": "bash", "args": {"command": "ls -la"}}]),
            AIMessage(content="", tool_calls=[{"id": "rw1", "name": "bash", "args": {"command": "env"}}]),
            AIMessage(content="", tool_calls=[{"id": "rw_edit", "name": "str_replace", "args": {"path": "/w/fix.py", "old_str": "a", "new_str": "b"}}]),
            AIMessage(content="", tool_calls=[{"id": "rw2", "name": "bash", "args": {"command": "pip list"}}]),
            AIMessage(content="", tool_calls=[{"id": "rw3", "name": "bash", "args": {"command": "which python"}}]),
            AIMessage(content="Done."),
        ]
        reset_model = _CapturingFakeMessagesListChatModel(responses=reset_responses)
        reset_mw = LoopDetectionMiddleware(jitter_warn_threshold=3, jitter_hard_limit=4)
        reset_graph = create_agent(model=reset_model, tools=[str_replace, bash], middleware=[ToolErrorHandlingMiddleware(), reset_mw])
        reset_graph.invoke({"messages": [("user", "Investigate and fix")]}, context={"thread_id": "errstag-reset-t", "run_id": "errstag-reset-r"})

        assert reset_mw.consume_stop_reason("errstag-reset-r") is None
        reset_warnings = [m for msgs in reset_model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert reset_warnings == []

    @pytest.mark.parametrize(
        "queries",
        [
            pytest.param([f"deerflow prompt cache guide{suffix}" for suffix in ("", " tips", " docs", " overview", " reference")], id="ascii"),
            pytest.param([f"deerflow prompt cache guide 中文{suffix}" for suffix in ("", " tips", " docs", " overview", " reference")], id="mixed"),
            pytest.param([f"deerflow prompt cache guide 中文文档{suffix}" for suffix in ("", " tips", " docs", " overview", " reference")], id="long-cjk"),
            pytest.param([f"Windows 11 installation guide 中文{suffix}" for suffix in ("", " tips", " docs", " overview", " reference")], id="integer-version"),
            pytest.param([f"Windows 11.0 installation guide 中文{suffix}" for suffix in ("", " tips", " docs", " overview", " reference")], id="dotted-version"),
            pytest.param([f"deerflow prompt cache guide 中文 2026{suffix}" for suffix in ("", " tips", " docs", " overview", " reference")], id="trailing-year"),
            pytest.param([f"Windows installation guide 中文 11.0{suffix}" for suffix in ("", " tips", " docs", " overview", " reference")], id="trailing-dotted-version"),
            pytest.param([f"prompt cache 中文{suffix}" for suffix in ("", " tips", " docs", " overview", " reference")], id="short-english"),
            pytest.param([f"{prefix}北京今日天气预报 2026" for prefix in ("", "查询", "最新", "实时", "详情")], id="joined-with-year"),
            pytest.param([f"2026 北京今日天气预报{suffix}" for suffix in ("", "查询", "最新", "实时", "详情")], id="year-with-joined-suffix"),
            pytest.param([f"deerflow prompt cache guide 中文 {s}" for s in ("tips", "docs", "overview", "reference", "examples")], id="no-base"),
            pytest.param([f"developer's prompt cache guide 中文 {s}" for s in ("docs", "overview", "examples", "tutorial", "reference")], id="possessive"),
            pytest.param([f"developer’s prompt cache guide 中文 {s}" for s in ("docs", "overview", "examples", "tutorial", "reference")], id="curly-possessive"),
            pytest.param([f"{name} prompt cache guide 中文" for name in ("deerflow", "Deerflow", "DeerFlow", "DEERFLOW", "DEERflow")], id="case-only"),
            pytest.param([f"DeerFlow prompt cache guide{suffix} 中文" for suffix in ("", " tips", " docs", " overview", " reference")], id="infix"),
            pytest.param([f"deerflow prompt cache guide 中文{suffix}" for suffix in ("", " TIPS", " DOCS", " OVERVIEW", " REFERENCE")], id="uppercase"),
            pytest.param(["deerflow prompt cache guide 中文" + s for s in ("", " tips", " docs", " overview")] + ["DeerFlow prompt cache guide 中文 reference"], id="case-at-stop"),
        ],
    )
    def test_jitter_unchanged_non_error_result_warns_and_hard_stops(self, queries):
        ran: list[str] = []

        @as_tool
        def web_search(query: str) -> str:
            """Search web."""
            ran.append(query)
            return "Cached snippet: no additional details found."

        responses = [AIMessage(content="", tool_calls=[{"id": f"q{i}", "name": "web_search", "args": {"query": q}}]) for i, q in enumerate(queries)] + [AIMessage(content="Done.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware(jitter_warn_threshold=3, jitter_hard_limit=5)
        graph = create_agent(model=model, tools=[web_search], middleware=[mw])
        graph.invoke({"messages": [("user", "Search prompt cache")]}, context={"thread_id": "jres-t", "run_id": "jres-r"})

        assert ran == queries[:4]
        assert mw.consume_stop_reason("jres-r") == "loop_capped"
        assert [i for i, msgs in enumerate(model.seen_messages) if any(isinstance(m, HumanMessage) and m.name == "loop_warning" for m in msgs)] == [3]
        warnings = [m.content for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert len(warnings) == 1
        assert "argument-jitter" in str(warnings[0])
        assert "identical stagnant results" in str(warnings[0])

        # Reworded queries returning distinct content must not trigger a warning.
        idx = {"n": 0}

        @as_tool
        def web_search_distinct(query: str) -> str:
            """Search web."""
            idx["n"] += 1
            return f"Unique page #{idx['n']} for {query}"

        ok_responses = [AIMessage(content="", tool_calls=[{"id": f"dq{i}", "name": "web_search", "args": {"query": q}}]) for i, q in enumerate(queries[:3])] + [AIMessage(content="Done.")]
        web_search_distinct.name = "web_search"
        ok_model = _CapturingFakeMessagesListChatModel(responses=ok_responses)
        ok_mw = LoopDetectionMiddleware(jitter_warn_threshold=3, jitter_hard_limit=5)
        ok_graph = create_agent(model=ok_model, tools=[web_search_distinct], middleware=[ok_mw])
        ok_graph.invoke({"messages": [("user", "Search prompt cache")]}, context={"thread_id": "jres-ok-t", "run_id": "jres-ok-r"})

        assert ok_mw.consume_stop_reason("jres-ok-r") is None
        assert [m for msgs in ok_model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"] == []

    def test_rotating_error_classes_across_edits_warns_and_hard_stops(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        step = {"n": 0}

        @as_tool
        def str_replace(path: str, old_str: str, new_str: str) -> str:
            """Apply edit."""
            return f"Updated {path}"

        @as_tool
        def bash(command: str) -> str:
            """Run tests."""
            step["n"] += 1
            err = "TypeError: bad operand" if step["n"] % 2 == 1 else "KeyError: 'id'"
            raise RuntimeError(f"{err}\nExit Code: 1")

        responses = []
        for i in range(6):
            responses.append(AIMessage(content="", tool_calls=[{"id": f"e{i}", "name": "str_replace", "args": {"path": "/w/app.py", "old_str": f"v{i}", "new_str": f"v{i + 1}"}}]))
            responses.append(AIMessage(content="", tool_calls=[{"id": f"b{i}", "name": "bash", "args": {"command": "pytest"}}]))
        responses.append(AIMessage(content="Done."))

        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[str_replace, bash], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "Fix app.py")]}, context={"thread_id": "rot-t", "run_id": "rot-r"})

        assert mw.consume_stop_reason("rot-r") == "loop_capped"
        warnings = [m.content for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert len(warnings) == 1
        assert "Unconverged error churn" in str(warnings[0])
        assert "TypeError" in str(warnings[0]) and "KeyError" in str(warnings[0])

    def test_distinct_unconverged_error_classes_across_edits_eventually_stops(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        errors = ["TypeError", "KeyError", "ValueError", "NameError", "IndexError", "ZeroDivisionError", "AttributeError"]
        step = {"n": 0}

        @as_tool
        def str_replace(path: str, old_str: str, new_str: str) -> str:
            """Apply edit."""
            return f"Updated {path}"

        @as_tool
        def bash(command: str) -> str:
            """Run tests."""
            err = errors[min(step["n"], len(errors) - 1)]
            step["n"] += 1
            raise RuntimeError(f"{err}: failure #{step['n']}\nExit Code: 1")

        responses = []
        for i in range(len(errors)):
            responses.append(AIMessage(content="", tool_calls=[{"id": f"de{i}", "name": "str_replace", "args": {"path": "/w/app.py", "old_str": f"a{i}", "new_str": f"b{i}"}}]))
            responses.append(AIMessage(content="", tool_calls=[{"id": f"db{i}", "name": "bash", "args": {"command": "pytest"}}]))
        responses.append(AIMessage(content="Done."))

        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[str_replace, bash], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "Fix app.py")]}, context={"thread_id": "drot-t", "run_id": "drot-r"})

        assert mw.consume_stop_reason("drot-r") == "loop_capped"
        warnings = [m.content for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert len(warnings) == 1
        assert "Unconverged error churn" in str(warnings[0])

    @pytest.mark.parametrize(("diff_changes", "stop_reason"), [(False, "loop_capped"), (True, None)], ids=["same-diff", "new-diff"])
    def test_parallel_success_resets_cross_edit_churn_only_while_it_is_new(self, diff_changes, stop_reason):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        errors = ["TypeError", "KeyError", "ValueError", "NameError", "IndexError", "ZeroDivisionError", "AttributeError", "OSError"]
        edits = []

        @as_tool
        def str_replace(path: str, old_str: str, new_str: str) -> str:
            """Apply edit."""
            edits.append(new_str)
            return f"Updated {path}"

        @as_tool
        def bash(command: str) -> str:
            """Run command."""
            if command == "git diff":
                return f"+{edits[-1]}" if diff_changes else "+same line"
            return f"Error: {errors[len(edits) - 1]}: failure"

        responses = []
        for i in range(len(errors)):
            responses.append(AIMessage(content="", tool_calls=[{"id": f"pe{i}", "name": "str_replace", "args": {"path": "/w/app.py", "old_str": f"a{i}", "new_str": f"b{i}"}}]))
            responses.append(AIMessage(content="", tool_calls=[{"id": f"pt{i}", "name": "bash", "args": {"command": "pytest"}}, {"id": f"pd{i}", "name": "bash", "args": {"command": "git diff"}}]))
        responses.append(AIMessage(content="Done."))
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=_CapturingFakeMessagesListChatModel(responses=responses), tools=[str_replace, bash], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "Fix app.py")]}, context={"thread_id": "pchurn-t", "run_id": "pchurn-r"})

        assert mw.consume_stop_reason("pchurn-r") == stop_reason

    def test_extract_error_signature_ignores_trailing_warning_noise(self):
        content = "\n".join(
            [
                "Error: Tool 'bash' failed with RuntimeError: AssertionError: 404 != 200",
                "warnings summary:",
                "  DeprecationWarning: pkg_resources is deprecated",
                "  PytestUnraisableExceptionWarning: unclosed resource",
            ]
        )
        msg = ToolMessage(content=content, tool_call_id="c1", name="bash", status="error")
        assert loop_detection_module._extract_error_signature(msg) == "AssertionError"

    def test_period_3_pingpong_cycle_warns_then_hard_stops(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        @as_tool
        def read_file(path: str) -> str:
            """Read file."""
            return "content"

        @as_tool
        def str_replace(path: str, old_str: str, new_str: str) -> str:
            """Apply edit."""
            return f"Updated {path}"

        @as_tool
        def bash(command: str) -> str:
            """Run tests."""
            raise RuntimeError("ValueError: invalid schema\nExit Code: 1")

        responses = []
        for i in range(4):
            responses.append(AIMessage(content="", tool_calls=[{"id": f"r{i}", "name": "read_file", "args": {"path": "/w/app.py"}}]))
            responses.append(AIMessage(content="", tool_calls=[{"id": f"e{i}", "name": "str_replace", "args": {"path": "/w/app.py", "old_str": f"x{i}", "new_str": f"y{i}"}}]))
            responses.append(AIMessage(content="", tool_calls=[{"id": f"b{i}", "name": "bash", "args": {"command": "pytest"}}]))
        responses.append(AIMessage(content="Done."))

        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware(warn_threshold=5, hard_limit=8, pingpong_warn_cycles=2, pingpong_hard_cycles=3)
        graph = create_agent(model=model, tools=[read_file, str_replace, bash], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "Fix app.py")]}, context={"thread_id": "p3-t", "run_id": "p3-r"})

        assert mw.consume_stop_reason("p3-r") == "loop_capped"
        warnings = [m.content for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert len(warnings) == 1
        assert "read_file -> str_replace -> bash" in str(warnings[0])
        assert "ValueError" in str(warnings[0])

    def test_stagnation_detection_disabled_keeps_all_new_detectors_inert(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        @as_tool
        def str_replace(path: str, old_str: str, new_str: str) -> str:
            """Apply edit."""
            return f"Updated {path}"

        @as_tool
        def bash(command: str) -> str:
            """Run command."""
            raise RuntimeError("ModuleNotFoundError: missing_pkg\nExit Code: 2")

        # 1. Ping-pong edit/bash stays inert when disabled (Layer 1 thresholds raised high).
        pp_responses = [
            AIMessage(content="", tool_calls=[{"id": f"pe{i}", "name": "str_replace", "args": {"path": "/w/a.py", "old_str": f"a{i}", "new_str": f"b{i}"}}])
            if i % 2 == 0
            else AIMessage(content="", tool_calls=[{"id": f"pb{i}", "name": "bash", "args": {"command": "pytest"}}])
            for i in range(6)
        ] + [AIMessage(content="Done.")]
        mw_pp = LoopDetectionMiddleware(warn_threshold=10, hard_limit=15, stagnation_detection_enabled=False)
        model_pp = _CapturingFakeMessagesListChatModel(responses=pp_responses)
        graph_pp = create_agent(model=model_pp, tools=[str_replace, bash], middleware=[ToolErrorHandlingMiddleware(), mw_pp])
        graph_pp.invoke({"messages": [("user", "Fix")]}, context={"thread_id": "off-pp", "run_id": "off-pp-r"})
        assert mw_pp.consume_stop_reason("off-pp-r") is None
        assert [m for msgs in model_pp.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"] == []

        # 2. Jitter + divergent-command error stagnation stay inert when disabled.
        cmds = ["pytest a.py", "pytest a.py -q", "pytest a.py -v", "ls -la", "env", "pip list"]
        jit_responses = [AIMessage(content="", tool_calls=[{"id": f"jc{i}", "name": "bash", "args": {"command": cmd}}]) for i, cmd in enumerate(cmds)] + [AIMessage(content="Done.")]
        mw_jit = LoopDetectionMiddleware(warn_threshold=10, hard_limit=15, stagnation_detection_enabled=False)
        model_jit = _CapturingFakeMessagesListChatModel(responses=jit_responses)
        graph_jit = create_agent(model=model_jit, tools=[bash], middleware=[ToolErrorHandlingMiddleware(), mw_jit])
        graph_jit.invoke({"messages": [("user", "Check")]}, context={"thread_id": "off-jit", "run_id": "off-jit-r"})
        assert mw_jit.consume_stop_reason("off-jit-r") is None
        assert [m for msgs in model_jit.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"] == []

    def test_stagnation_warn_once_dedup_before_hard_stop(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        @as_tool
        def bash(command: str) -> str:
            """Run tests."""
            raise RuntimeError("ModuleNotFoundError: No module named 'missing_pkg'\nExit Code: 2")

        cmds = ["pytest a.py", "pytest a.py -q", "pytest a.py -v", "pytest a.py -vv", "pytest a.py -s", "pytest a.py -x"]
        responses = [AIMessage(content="", tool_calls=[{"id": f"w{i}", "name": "bash", "args": {"command": cmd}}]) for i, cmd in enumerate(cmds)] + [AIMessage(content="Done.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware(jitter_warn_threshold=3, jitter_hard_limit=6)
        graph = create_agent(model=model, tools=[bash], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "Run pytest")]}, context={"thread_id": "dedup-t", "run_id": "dedup-r"})

        assert mw.consume_stop_reason("dedup-r") == "loop_capped"
        warnings = [m.content for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert len(warnings) == 1
        assert "argument-jitter" in str(warnings[0])

    def test_layer1_precedence_over_stagnation_warning_when_both_qualify(self):
        mw = LoopDetectionMiddleware(warn_threshold=2, hard_limit=5, jitter_warn_threshold=3, jitter_hard_limit=5)
        runtime = _make_runtime("prec-t", "prec-r")

        ai1 = AIMessage(id="ai1", content="", tool_calls=[{"id": "c1", "name": "bash", "args": {"command": "pytest tests/a.py"}}])
        tm1 = ToolMessage(content="ModuleNotFoundError: missing", tool_call_id="c1", name="bash", status="error")
        ai2 = AIMessage(id="ai2", content="", tool_calls=[{"id": "c2", "name": "bash", "args": {"command": "pytest tests/a.py -q"}}])
        tm2 = ToolMessage(content="ModuleNotFoundError: missing", tool_call_id="c2", name="bash", status="error")
        ai3 = AIMessage(id="ai3", content="", tool_calls=[{"id": "c3", "name": "bash", "args": {"command": "pytest tests/a.py"}}])

        assert mw._track_and_check({"messages": [ai1]}, runtime) is None
        assert mw._track_and_check({"messages": [ai1, tm1, ai2]}, runtime) is None
        decision = mw._track_and_check({"messages": [ai1, tm1, ai2, tm2, ai3]}, runtime)

        assert decision is not None
        assert decision.action == "warn"
        assert decision.detection_layer == "identical_call_set"
        assert not mw._stagnation_warned.get(_scope_key("prec-t", "prec-r"))

    def test_mixed_batch_sibling_error_does_not_penalize_succeeding_bash(self):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        ran: list[str] = []

        @as_tool
        def bash(command: str) -> str:
            """Run shell command."""
            ran.append(command)
            return f"ok: {command}"

        @as_tool
        def read_file(path: str) -> str:
            """Read file."""
            raise FileNotFoundError(f"No such file: {path}")

        responses = [
            AIMessage(
                content="",
                tool_calls=[
                    {"id": f"b{i}", "name": "bash", "args": {"command": f"echo step-{i}"}},
                    {"id": f"r{i}", "name": "read_file", "args": {"path": f"/missing_{i}.txt"}},
                ],
            )
            for i in range(4)
        ] + [
            AIMessage(content="", tool_calls=[{"id": "zip1", "name": "bash", "args": {"command": "zip -r outputs.zip ."}}]),
            AIMessage(content="Packaged outputs."),
        ]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[bash, read_file], middleware=[ToolErrorHandlingMiddleware(), mw])
        result = graph.invoke({"messages": [("user", "Prepare outputs")]}, context={"thread_id": "mix-t", "run_id": "mix-r"})

        assert result["messages"][-1].content == "Packaged outputs."
        assert "zip -r outputs.zip ." in ran
        assert mw.consume_stop_reason("mix-r") is None
        assert [m for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"] == []

    @pytest.mark.parametrize("one_page_succeeds", [True, False])
    def test_parallel_fetches_only_stop_when_the_whole_batch_keeps_failing(self, one_page_succeeds):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        rounds = 6
        fetched: list[str] = []

        @as_tool
        def web_fetch(url: str) -> str:
            """Fetch URL."""
            if url.endswith("/blocked"):
                return "Error: HTTP 403 Forbidden"
            fetched.append(url)
            return f"article at {url}"

        paths = ["blocked", "article"] if one_page_succeeds else ["blocked", "other/blocked"]
        responses = [
            AIMessage(
                content="",
                tool_calls=[{"id": f"f{i}-{n}", "name": "web_fetch", "args": {"url": f"https://site{i}.example/{path}"}} for n, path in enumerate(paths)],
            )
            for i in range(rounds)
        ] + [AIMessage(content="Research complete.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[web_fetch], middleware=[ToolErrorHandlingMiddleware(), mw])
        result = graph.invoke({"messages": [("user", "Research these sites")]}, context={"thread_id": "par-t", "run_id": "par-r"})

        warnings = [m for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        if one_page_succeeds:
            assert len(fetched) == rounds
            assert result["messages"][-1].content == "Research complete."
            assert mw.consume_stop_reason("par-r") is None
            assert warnings == []
        else:
            assert mw.consume_stop_reason("par-r") == "loop_capped"
            assert warnings

    @pytest.mark.parametrize(
        ("window_size", "reads_between"),
        [
            pytest.param(20, 0, id="every-batch-in-window"),
            pytest.param(5, 0, id="first-success-evicted"),
            pytest.param(20, 3, id="first-success-evicted-by-other-calls"),
        ],
    )
    def test_repeated_success_does_not_hide_a_failing_parallel_sibling(self, window_size, reads_between):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        @as_tool
        def bash(command: str) -> str:
            """Run command."""
            return "/workspace" if command == "pwd" else "Error: ModuleNotFoundError: No module named 'x'"

        @as_tool
        def read_file(path: str) -> str:
            """Read file."""
            return f"text of {path}"

        scripts = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
        responses = []
        for i, name in enumerate(scripts):
            bad = {"id": f"bad{i}", "name": "bash", "args": {"command": f"python {name}.py"}}
            pwd = {"id": f"pwd{i}", "name": "bash", "args": {"command": "pwd"}}
            responses.append(AIMessage(content="", tool_calls=[bad, pwd]))
            for n in range(reads_between):
                responses.append(AIMessage(content="", tool_calls=[{"id": f"read{i}-{n}", "name": "read_file", "args": {"path": f"/{name}{n}.txt"}}]))
        responses.append(AIMessage(content="done"))
        mw = LoopDetectionMiddleware(window_size=window_size)
        graph = create_agent(model=_CapturingFakeMessagesListChatModel(responses=responses), tools=[bash, read_file], middleware=[ToolErrorHandlingMiddleware(), mw])
        graph.invoke({"messages": [("user", "run them")]}, context={"thread_id": "rep-t", "run_id": "rep-r"})

        assert mw.consume_stop_reason("rep-r") == "loop_capped"

    def test_successful_batch_commands_on_distinct_files_are_not_stopped(self):
        ran: list[str] = []

        @as_tool
        def bash(command: str) -> str:
            """Render CSV."""
            ran.append(command)
            return "done"

        cmds = [f"python render.py --output-dir reports --theme dark city{n}.csv" for n in range(1, 6)]
        responses = [AIMessage(content="", tool_calls=[{"id": f"csv{i}", "name": "bash", "args": {"command": cmd}}]) for i, cmd in enumerate(cmds)] + [AIMessage(content="All 5 rendered.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[bash], middleware=[mw])
        result = graph.invoke({"messages": [("user", "Render reports")]}, context={"thread_id": "csv-t", "run_id": "csv-r"})

        assert result["messages"][-1].content == "All 5 rendered."
        assert ran == cmds
        assert mw.consume_stop_reason("csv-r") is None
        assert [m for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"] == []

    @pytest.mark.parametrize("enabled", [True, False])
    def test_malformed_web_fetch_url_does_not_crash_after_model(self, enabled):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        @as_tool
        def web_fetch(url: str) -> str:
            """Fetch URL."""
            raise ValueError(f"Invalid URL: {url}")

        responses = [
            AIMessage(content="", tool_calls=[{"id": "bad_url", "name": "web_fetch", "args": {"url": "https://[::1"}}]),
            AIMessage(content="Handled invalid URL."),
        ]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware(stagnation_detection_enabled=enabled)
        graph = create_agent(model=model, tools=[web_fetch], middleware=[ToolErrorHandlingMiddleware(), mw])
        result = graph.invoke({"messages": [("user", "Fetch page")]}, context={"thread_id": f"url-{enabled}", "run_id": f"url-r-{enabled}"})

        assert result["messages"][-1].content == "Handled invalid URL."
        assert mw.consume_stop_reason(f"url-r-{enabled}") is None

    def test_unclassified_bash_unknown_errors_do_not_merge_across_unrelated_commands(self):
        from types import SimpleNamespace

        from deerflow.sandbox.sandbox import CommandOutput
        from deerflow.sandbox.tools import _bash_command_result

        mw = LoopDetectionMiddleware()
        runtime = _make_runtime("unk-t", "unk-r")
        steps = [
            ("c1", "git diff --exit-code", CommandOutput(output="diff --git a/x b/x", exit_code=1), "diff --git a/x b/x\nExit Code: 1"),
            ("c2", "ls /missing", CommandOutput(output="ls: cannot access '/missing'", exit_code=2), "ls: cannot access '/missing'\nExit Code: 2"),
            ("c3", "jq . broken.json", CommandOutput(output="parse error: Invalid numeric literal", exit_code=4), "parse error: Invalid numeric literal\nExit Code: 4"),
            ("c4", "gzip -t bad.gz", CommandOutput(output="gzip: bad.gz: invalid compressed data", exit_code=1), "gzip: bad.gz: invalid compressed data\nExit Code: 1"),
        ]
        messages = []
        for idx, (cid, cmd, out, text) in enumerate(steps, start=1):
            ai = AIMessage(id=f"ai-{idx}", content="", tool_calls=[{"id": cid, "name": "bash", "args": {"command": cmd}}])
            messages.append(ai)
            assert mw._track_and_check({"messages": list(messages)}, runtime) is None
            tm = _bash_command_result(SimpleNamespace(tool_call_id=cid), out, text)
            assert isinstance(tm, ToolMessage)
            messages.append(tm)

        pwd_ai = AIMessage(id="ai-5", content="", tool_calls=[{"id": "c5", "name": "bash", "args": {"command": "pwd"}}])
        messages.append(pwd_ai)
        assert mw._track_and_check({"messages": list(messages)}, runtime) is None
        assert mw.consume_stop_reason("unk-r") is None

    def test_distinct_cjk_web_searches_sharing_ascii_token_are_not_stopped(self):
        ran: list[str] = []

        @as_tool
        def web_search(query: str) -> str:
            """Search the web."""
            ran.append(query)
            return "No results found."

        queries = [
            "2026年 比亚迪 财报",
            "2026年 宁德时代 营收",
            "2026年 蔚来 销量",
            "2026年 小鹏 交付量",
            "2026年 理想 利润",
        ]
        responses = [AIMessage(content="", tool_calls=[{"id": f"cn{i}", "name": "web_search", "args": {"query": q}}]) for i, q in enumerate(queries)] + [AIMessage(content="Finished all 5 queries.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[web_search], middleware=[mw])
        result = graph.invoke({"messages": [("user", "调研2026年五家新能源车企财报")]}, context={"thread_id": "cjk-fp-t", "run_id": "cjk-fp-r"})

        assert result["messages"][-1].content == "Finished all 5 queries."
        assert ran == queries
        assert mw.consume_stop_reason("cjk-fp-r") is None
        assert [m for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"] == []

    @pytest.mark.parametrize("template", ["{base} {word}", "{base}{word}", "{word} {base}", "{word}{base}", "{word}：{base}"])
    def test_pure_cjk_web_search_jitter_loop_warns_and_hard_stops(self, template):
        ran: list[str] = []

        @as_tool
        def web_search(query: str) -> str:
            """Search the web."""
            ran.append(query)
            return "No results found."

        base = "北京今日天气预报"
        queries = [base, *(template.format(base=base, word=word) for word in ("查询", "最新", "实时", "详情"))]
        responses = [AIMessage(content="", tool_calls=[{"id": f"jcn{i}", "name": "web_search", "args": {"query": q}}]) for i, q in enumerate(queries)] + [AIMessage(content="Should not reach.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[web_search], middleware=[mw])
        result = graph.invoke({"messages": [("user", "查北京天气")]}, context={"thread_id": "cjk-fn-t", "run_id": "cjk-fn-r"})

        warnings = [m for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert len(warnings) == 1
        assert "jitter" in str(warnings[0].content).lower()
        assert len(ran) == 4
        assert mw.consume_stop_reason("cjk-fn-r") == "loop_capped"
        assert "[FORCED STOP]" in str(result["messages"][-1].content)

    @pytest.mark.parametrize(
        ("raw", "expected_present", "expected_absent"),
        [
            ("src/app.py --output-dir=reports https://example.com/a/b", {"src/app.py", "--output-dir", "report", "https://example.com/a/b"}, {"a"}),
            ("running tests boxes class x 1", {"runn", "test", "box", "class"}, {"x", "1"}),
            ("F 股价 第1章", {"f", "股价", "第", "1", "章"}, set()),
            ("café über москва 한국어 테스트", {"café", "über", "москва", "한국어", "테스트"}, {"caf"}),
            ("東京タワー テスト", {"東京", "京タ", "タワ", "ワー", "テス", "スト"}, set()),
        ],
    )
    def test_jitter_tokenizer_preserves_ascii_parity_and_multilingual_tokens(self, raw, expected_present, expected_absent):
        from deerflow.agents.middlewares.loop_detection_middleware import _extract_jitter_feature

        feat = _extract_jitter_feature([{"name": "web_search", "args": {"query": raw}}])
        assert feat is not None
        _, tokens = feat
        assert expected_present <= tokens
        assert tokens.isdisjoint(expected_absent)

    @pytest.mark.parametrize(
        ("pattern", "globs", "stop_reason", "expected_warnings"),
        [
            pytest.param("RETRY_DELAY", ("**/*.py", "**/*.ts", "**/*.js", "**/*.toml", "**/*.yaml"), None, [], id="distinct-globs"),
            pytest.param("RETRY_DELAY", ("*.py", "**/*.py", "./**/*.py", "**/**/*.py", "**//*.py"), "loop_capped", [3], id="equivalent-globs"),
            pytest.param("RETRY_DELAY", ("./*.yaml", "././*.yaml", ".//*.yaml", "././/*.yaml", "*.yaml"), None, [3], id="root-only-to-recursive"),
            pytest.param("RETRY_DELAY", None, "loop_capped", [3], id="only-result-limit"),
            pytest.param("(", ("*.py", "*.ts", "*.js", "*.toml", "*.yaml"), "loop_capped", [3], id="invalid-regex"),
        ],
    )
    def test_grep_jitter_distinguishes_file_filters(self, tmp_path, monkeypatch, pattern, globs, stop_reason, expected_warnings):
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
        from deerflow.agents.thread_state import ThreadState
        from deerflow.sandbox import tools
        from deerflow.sandbox.local.local_sandbox import LocalSandbox

        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "settings.yaml").write_text("RETRY_DELAY: 30\n", encoding="utf-8", newline="\n")
        sandbox = LocalSandbox("local")
        monkeypatch.setattr(tools, "ensure_sandbox_initialized", lambda runtime: sandbox)
        responses = []
        for i, glob in enumerate(globs or ("**/*.py",) * 5, 1):
            args = {"path": "/mnt/user-data/workspace", "pattern": pattern, "glob": glob}
            if globs is None:
                args["max_results"] = i
            responses.append(AIMessage(content="", tool_calls=[{"id": f"grep-{i}", "name": "grep", "args": args}]))
        model = _CapturingFakeMessagesListChatModel(responses=[*responses, AIMessage(content="Done.")])
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[tools.grep_tool], middleware=[ToolErrorHandlingMiddleware(), mw], state_schema=ThreadState)
        state = {
            "messages": [("user", "Find the retry delay.")],
            "sandbox": {"sandbox_id": "local"},
            "thread_data": {"workspace_path": str(tmp_path)},
            "thread_directories_created": True,
        }
        result = graph.invoke(state, context={"thread_id": "grep-t", "run_id": "grep-r"})

        results = [m.content for m in result["messages"] if isinstance(m, ToolMessage)]
        warnings = [i for i, msgs in enumerate(model.seen_messages) if any(isinstance(m, HumanMessage) and m.name == "loop_warning" for m in msgs)]
        assert mw.consume_stop_reason("grep-r") == stop_reason
        assert warnings == expected_warnings
        if stop_reason is None:
            assert len(results) == 5
            assert "RETRY_DELAY: 30" in results[-1]
        else:
            assert len(results) == 4

    def test_distinct_cjk_grep_patterns_in_same_dir_do_not_trigger_jitter(self):
        from deerflow.agents.middlewares.loop_detection_middleware import (
            _CallObservation,
            _extract_jitter_feature,
            _extract_target_signature,
            _jaccard_similarity,
        )

        patterns = ["用户认证流程", "订单支付结算", "权限角色校验"]
        calls = [[{"name": "grep", "args": {"path": "docs", "pattern": pat}}] for pat in patterns]
        feats = [_extract_jitter_feature(c) for c in calls]
        assert all(f is not None for f in feats)
        assert _jaccard_similarity(feats[0][1], feats[1][1]) < 0.55
        assert _jaccard_similarity(feats[0][1], feats[2][1]) < 0.55

        mw = LoopDetectionMiddleware()
        history = [
            _CallObservation(
                call_hash=f"h{i}",
                message_id=f"m{i}",
                result_hash="err",
                raw_result_hash="err",
                tool_names=("grep",),
                jitter_feature=feats[i],
                target_signature=_extract_target_signature(calls[i]),
                is_error=True,
                error_signature="EmptyOrNotFound",
                settled=(i < 2),
            )
            for i in range(3)
        ]
        decision, warn_key = mw._check_jitter_stagnation(history, history[-1], ("grep-t", "grep-r"))
        assert decision is None and warn_key is None

    @pytest.mark.parametrize(
        ("query", "next_query", "expect_pingpong"),
        [
            ("比亚迪财务数据", "比亚迪财务数据", True),
            ("比亚迪财务数据", "宁德时代产能规划", False),
            ("DeerFlow 中文文档", "deerflow 中文文档", True),
            ("DeerFlow 中文文档", "deerflow 中文文档 tips", False),
        ],
    )
    def test_cjk_target_signatures_are_distinct_and_control_pingpong_breakout(self, query, next_query, expect_pingpong):
        from deerflow.agents.middlewares.loop_detection_middleware import _extract_target_signature

        sig_a = _extract_target_signature([{"name": "web_search", "args": {"query": query}}])
        sig_b = _extract_target_signature([{"name": "web_search", "args": {"query": next_query}}])
        assert sig_a is not None and sig_b is not None
        assert (sig_a == sig_b) is expect_pingpong

        mw = LoopDetectionMiddleware(warn_threshold=5, jitter_warn_threshold=5)
        runtime = _make_runtime(f"cjk-pp-t-{expect_pingpong}", f"cjk-pp-r-{expect_pingpong}")
        messages = []
        # Establish 2 cycles of web_search(error on query A) <-> read_file(same content)
        for cycle in range(2):
            ws_id = f"ws-{cycle}"
            rf_id = f"rf-{cycle}"
            messages.append(AIMessage(id=f"ai-ws-{cycle}", content="", tool_calls=[{"id": ws_id, "name": "web_search", "args": {"query": query if cycle == 0 else query.lower()}}]))
            mw._track_and_check({"messages": list(messages)}, runtime)
            messages.append(ToolMessage(content="TimeoutError: search timed out", tool_call_id=ws_id, name="web_search", status="error"))
            messages.append(AIMessage(id=f"ai-rf-{cycle}", content="", tool_calls=[{"id": rf_id, "name": "read_file", "args": {"path": "/notes.md"}}]))
            mw._track_and_check({"messages": list(messages)}, runtime)
            messages.append(ToolMessage(content="notes content", tool_call_id=rf_id, name="read_file", status="success"))

        messages.append(AIMessage(id="ai-next", content="", tool_calls=[{"id": "ws-next", "name": "web_search", "args": {"query": next_query}}]))
        decision = mw._track_and_check({"messages": list(messages)}, runtime)
        if expect_pingpong:
            assert decision is not None
            assert decision.detection_layer == "pingpong_cycle"
            assert decision.action == "warn"
        else:
            assert decision is None

    @pytest.mark.parametrize(
        ("case_id", "queries"),
        [
            ("tickers", [f"{ticker} 年度财务报告" for ticker in ("AAPL", "MSFT", "GOOG", "NVDA", "TSLA")]),
            ("years", [f"比亚迪 {year} 年度报告" for year in range(2019, 2024)]),
            ("tickers-shared-year", [f"{ticker} 2026 年度财务报告" for ticker in ("AAPL", "MSFT", "GOOG", "NVDA", "TSLA")]),
            ("cities", [f"{city} 年度统计公报" for city in ("北京", "上海", "深圳", "杭州", "广州")]),
            ("unspaced", [f"{city}年度统计公报" for city in ("北京", "上海", "深圳", "杭州", "广州")]),
            ("suffix", [f"2026 年度统计公报 {city}" for city in ("北京", "上海", "深圳", "杭州", "广州")]),
            ("letters", [f"{ticker} 股价" for ticker in "FTVCD"]),
            ("chapters", [f"第{i}章" for i in range(1, 6)]),
            ("comparison", [f"{ticker} 2026 年度财务报告" for ticker in ("AAPL", "MSFT", "GOOG", "NVDA", "AAPL MSFT GOOG NVDA")]),
            ("symbols", ["年度财务报告", *(f"年度财务报告 {ticker}" for ticker in ("AAPL", "MSFT", "GOOG", "NVDA"))]),
            ("lowercase-symbols", ["年度财务报告", *(f"年度财务报告 {ticker}" for ticker in ("aapl", "msft", "goog", "nvda"))]),
            ("city-expansion", ["年度统计公报", *(f"年度统计公报 {city}" for city in ("北京", "上海", "深圳", "杭州"))]),
            ("city-summary", ["年度统计公报" + s for s in ("", " 北京 海淀 朝阳", " 上海 浦东 黄浦", " 杭州 西湖 余杭", " 北京 上海 杭州")]),
            ("stock-summary", ["年度财务报告" + s for s in ("", " aapl apple iphone", " msft microsoft azure", " goog google android", " aapl msft goog")]),
            ("ambiguous-symbols", [f"{symbol} 年度财务报告" for symbol in ("TIPS", "DOCS", "PDF", "SUMMARY", "LATEST")]),
            ("ambiguous-symbols-year", [f"{symbol} 2026 年度财务报告" for symbol in ("TIPS", "DOCS", "PDF", "SUMMARY", "LATEST")]),
            ("symbols-region", [f"US {symbol} 2026 年度财务报告" for symbol in ("TIPS", "DOCS", "PDF", "SUMMARY", "LATEST")]),
            ("exchange-symbols", [f"US NYSE {symbol} 2026 年度财务报告" for symbol in ("TIPS", "DOCS", "PDF", "SUMMARY", "LATEST")]),
            ("symbols-without-year", [f"US NYSE 年度财务报告 {symbol}" for symbol in ("TIPS", "DOCS", "PDF", "SUMMARY", "LATEST")]),
            ("symbols-without-year-after-base", ["US NYSE 年度财务报告" + s for s in ("", " TIPS", " DOCS", " PDF", " SUMMARY")]),
            ("symbols-at-end", [f"US NYSE 2026 年度财务报告 {symbol}" for symbol in ("TIPS", "DOCS", "PDF", "SUMMARY", "LATEST")]),
            ("symbols-after-base", ["US NYSE 2026 年度财务报告" + s for s in ("", " TIPS", " DOCS", " PDF", " SUMMARY")]),
            ("symbols-after-title", ["年度财务报告" + s for s in ("", " tips", " docs", " pdf", " summary")]),
            ("page-after-base", ["页面加载性能分析 deerflow route" + s for s in ("", " docs", " overview", " examples", " tutorial")]),
            ("symbols-after-year", [f"年度财务报告 US NYSE 2026 {symbol}" for symbol in ("tips", "docs", "pdf", "summary", "latest")]),
            ("spaced-label", [f"deerflow web api endpoint : {word} 中文" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("other-names", [f"deerflow web api component {word} 中文" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("marked-names", [f"deerflow web api endpoint: {word} 中文" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("supplementary", [f"{name} market analysis annual report statistics" for name in "𠮷𠀀𠮟𠀋𠜎"]),
            ("route-names", [f"deerflow route {word} 页面加载性能分析" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("english-route-names", [f"deerflow web route {word} 中文" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("english-route-after-base", [f"deerflow web route{suffix} 中文" for suffix in ("", " docs", " overview", " examples", " tutorial")]),
            ("route-after-base", ["deerflow route 页面加载性能分析", *(f"deerflow route {word} 页面加载性能分析" for word in ("docs", "overview", "examples", "tutorial"))]),
            ("route-at-end", [f"页面加载性能分析 deerflow route {word}" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("module-names", [f"project api module {word} 使用说明" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("quoted-phrases", [f'软件技术文档 "deerflow {word} guide"' for word in ("tips", "docs", "pdf", "summary", "latest")]),
            ("single-quotes", [f"developer's 'prompt {word} cache guide' 中文" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("curly-quotes", [f"deerflow ‘prompt {word} cache guide’ 中文" for word in ("docs", "overview", "examples", "tutorial", "reference")]),
            ("compounds", [f"{word}引擎 使用性能分析报告" for word in ("查询", "搜索", "最新", "实时", "详细")]),
            ("hangul", [f"{city} 한국 경제 연간 연구 통계 보고서" for city in ("서울", "부산", "대구", "인천", "대전")]),
            ("numbered", ["年度统计公报", *(f"年度统计公报 {year}" for year in range(2020, 2024))]),
            ("ordered", [f"{route} 高铁时刻表" for route in ("北京 上海 广州", "上海 北京 广州", "广州 北京 上海", "北京 广州 上海", "上海 广州 北京")]),
        ],
    )
    def test_distinct_identifiers_with_shared_cjk_phrase_are_not_stopped(self, case_id, queries):
        ran: list[str] = []

        @as_tool
        def web_search(query: str) -> str:
            """Search the web."""
            ran.append(query)
            return "No results found."

        responses = [AIMessage(content="", tool_calls=[{"id": f"id-{case_id}-{i}", "name": "web_search", "args": {"query": q}}]) for i, q in enumerate(queries)] + [AIMessage(content="Completed all 5 queries.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[web_search], middleware=[mw])
        result = graph.invoke({"messages": [("user", "Search reports")]}, context={"thread_id": f"cjk-id-t-{case_id}", "run_id": f"cjk-id-r-{case_id}"})

        signatures = {loop_detection_module._extract_target_signature([{"name": "web_search", "args": {"query": q}}]) for q in queries}
        assert None not in signatures and len(signatures) == len(queries)
        assert result["messages"][-1].content == "Completed all 5 queries."
        assert ran == queries
        assert mw.consume_stop_reason(f"cjk-id-r-{case_id}") is None
        assert [m for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"] == []

    def test_cjk_jitter_warns_once_per_target_with_the_same_empty_result(self):
        ran = []

        @as_tool
        def web_search(query: str) -> str:
            """Search the web."""
            ran.append(query)
            return "No results found."

        queries = [f"{city}今日天气预报{suffix}" for city in ("北京", "上海") for suffix in ("", " 最新", " 实时", " 详情")]
        responses = [AIMessage(content="", tool_calls=[{"id": f"city-{i}", "name": "web_search", "args": {"query": q}}]) for i, q in enumerate(queries)]
        model = _CapturingFakeMessagesListChatModel(responses=[*responses, AIMessage(content="Done.")])
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[web_search], middleware=[mw])
        graph.invoke({"messages": [("user", "Check both cities")]}, context={"thread_id": "cities-t", "run_id": "cities-r"})

        assert ran == queries
        assert [i for i, msgs in enumerate(model.seen_messages) if any(isinstance(m, HumanMessage) and m.name == "loop_warning" for m in msgs)] == [3, 7]
        assert mw.consume_stop_reason("cities-r") is None

    @pytest.mark.parametrize("query", ["北京天气预报", "Beijing weather forecast"])
    def test_search_time_ranges_are_distinct_targets(self, query):
        ran = []

        @as_tool
        def web_search(query: str, time_range: str | None = None) -> str:
            """Search the web."""
            ran.append(time_range)
            return "No results found."

        ranges = [None, "day", "week", "month", "year"]
        calls = [{"id": f"range-{i}", "name": "web_search", "args": {"query": query, "time_range": period}} for i, period in enumerate(ranges)]
        model = _CapturingFakeMessagesListChatModel(responses=[AIMessage(content="", tool_calls=[call]) for call in calls] + [AIMessage(content="Done.")])
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[web_search], middleware=[mw])
        graph.invoke({"messages": [("user", "Check the weather")]}, context={"thread_id": "range-t", "run_id": "range-r"})

        assert ran == ranges
        assert len({loop_detection_module._extract_target_signature([call]) for call in calls}) == len(ranges)
        assert mw.consume_stop_reason("range-r") is None
        assert not any(isinstance(m, HumanMessage) and m.name == "loop_warning" for msgs in model.seen_messages for m in msgs)

    @pytest.mark.parametrize("configured_limit", [5, None])
    def test_search_limit_retries_only_stop_when_results_stagnate(self, monkeypatch, configured_limit):
        from ddgs.ddgs import DDGS
        from ddgs.results import TextResult

        from deerflow.community.ddg_search.tools import web_search_tool
        from deerflow.config.app_config import AppConfig, pop_current_app_config, push_current_app_config
        from deerflow.config.tool_config import ToolConfig

        options = {"max_results": configured_limit} if configured_limit is not None else {}
        tool = ToolConfig(name="web_search", group="web", use="deerflow.community.ddg_search.tools:web_search_tool", **options)
        rows = [TextResult(title=f"Result {i}", href=f"https://example.com/{i}", body="Weather") for i in range(6)]
        engine = SimpleNamespace(provider="offline", name="offline", search=MagicMock(return_value=rows))
        monkeypatch.setattr(DDGS, "_get_network_client", lambda self: None)
        monkeypatch.setattr(DDGS, "_get_engines", lambda self, category, backend: [engine])

        calls = [{"id": f"limit-{i}", "name": "web_search", "args": {"query": "Beijing weather forecast", "time_range": "week", "max_results": i}} for i in range(1, 7)]
        model = _CapturingFakeMessagesListChatModel(responses=[AIMessage(content="", tool_calls=[call]) for call in calls] + [AIMessage(content="Done.")])
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[web_search_tool], middleware=[mw])
        push_current_app_config(AppConfig(sandbox={"use": "test"}, tools=[tool]))
        try:
            result = graph.invoke({"messages": [("user", "Check the weather")]}, context={"thread_id": "limit-t", "run_id": "limit-r"})
        finally:
            pop_current_app_config()

        counts = [json.loads(m.content)["total_results"] for m in result["messages"] if isinstance(m, ToolMessage)]
        assert counts == ([5] * 4 if configured_limit else [1, 2, 3, 4, 5, 6])
        assert mw.consume_stop_reason("limit-r") == ("loop_capped" if configured_limit else None)

    @pytest.mark.parametrize("base", ["比亚迪 2026 财报", "AAPL 2026 财报", "AAPL 财报 2026"])
    def test_mixed_cjk_additive_jitter_still_warns_and_hard_stops(self, base):
        ran: list[str] = []

        @as_tool
        def web_search(query: str) -> str:
            """Search the web."""
            ran.append(query)
            return "No results found."

        queries = [base + suffix for suffix in ("", " pdf", " 详情", " 最新", " 汇总")]
        responses = [AIMessage(content="", tool_calls=[{"id": f"add-{i}", "name": "web_search", "args": {"query": q}}]) for i, q in enumerate(queries)] + [AIMessage(content="Should not reach.")]
        model = _CapturingFakeMessagesListChatModel(responses=responses)
        mw = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[web_search], middleware=[mw])
        result = graph.invoke({"messages": [("user", f"查{base}")]}, context={"thread_id": "cjk-add-t", "run_id": "cjk-add-r"})

        warnings = [m for msgs in model.seen_messages for m in msgs if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        assert len(warnings) == 1
        assert "jitter" in str(warnings[0].content).lower()
        assert ran == queries[:4]
        assert [i for i, msgs in enumerate(model.seen_messages) if any(isinstance(m, HumanMessage) and m.name == "loop_warning" for m in msgs)] == [3]
        assert mw.consume_stop_reason("cjk-add-r") == "loop_capped"
        assert "[FORCED STOP]" in str(result["messages"][-1].content)
