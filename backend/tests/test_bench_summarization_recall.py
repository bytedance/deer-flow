"""Offline tests for scripts/benchmark/summarization_recall: stub models, no network, no developer config."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from deerflow.agents.middlewares.todo_middleware import TODO_REMINDER_MESSAGE_NAME
from deerflow.agents.thread_state import DeltaThreadState, ThreadState
from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
from deerflow.config.tracing_config import get_tracing_config, reset_tracing_config

pytestmark = pytest.mark.benchmark

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "benchmark" / "summarization_recall"
# The benchmark scripts import each other as top-level modules (``from fixtures import ...``).
_BENCH_MODULES = ("runner", "fixtures", "policies", "report", "transcripts", "transcripts.synthetic", "transcripts.real")
_CODE = re.compile(r"region (\d+) is (Z\d+)")


class _Summarizer(BaseChatModel):
    """Summary model stub: keeps every planted deploy code it is shown, unless ``forget``."""

    prompts: list[str] = []
    forget: bool = False

    @property
    def _llm_type(self) -> str:
        return "bench-summarizer"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        prompt = "\n".join(str(m.content) for m in messages)
        self.prompts.append(prompt)
        codes = {} if self.forget else dict(_CODE.findall(prompt))
        text = "\n".join(f"The deploy code for region {r} is {c}." for r, c in sorted(codes.items(), key=lambda kv: int(kv[0]))) or "No codes."
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])


class _Oneshot(BaseChatModel):
    """Question writer, answerer and judge stub, keyed on the runner's prompts."""

    overrides: list[dict] = []  # model_overrides of every create_chat_model call

    @property
    def _llm_type(self) -> str:
        return "bench-oneshot"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        system = next(str(m.content) for m in messages if isinstance(m, SystemMessage))
        user = str(messages[-1].content)
        if system.startswith("You are building a factual recall exam"):
            out = json.dumps([{"q": f"What is the deploy code for region {r}?", "gold": c, "where": f"region {r} is {c}"} for r, c in _CODE.findall(user)])
        elif system.startswith("You are an AI agent resuming"):
            region = re.search(r"region (\d+)\?", user).group(1)
            found = re.search(rf"region {region} is (Z\d+)", system)
            out = found.group(1) if found else "NOT IN CONTEXT; unknown"
        elif system.startswith("Score this answer"):
            gold = re.search(r"^GOLD: (\S+)", system, re.M).group(1)
            out = json.dumps({"score": 2 if gold in user else 0, "why": "stub"})
        else:
            raise AssertionError(f"unexpected prompt: {system[:80]!r}")
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=out))])


@pytest.fixture
def bench(monkeypatch):
    """Import the benchmark modules from their directory, and drop them afterwards."""
    saved = {name: sys.modules.pop(name) for name in _BENCH_MODULES if name in sys.modules}
    monkeypatch.syspath_prepend(str(_BENCH_DIR))
    try:
        yield importlib.import_module("runner"), importlib.import_module("fixtures"), importlib.import_module("transcripts.synthetic")
    finally:
        for name in _BENCH_MODULES:
            sys.modules.pop(name, None)
        sys.modules.update(saved)


@pytest.fixture
def oneshot(monkeypatch):
    model = _Oneshot(overrides=[])

    def factory(*args, **kwargs):
        model.overrides.append(kwargs.get("model_overrides"))
        return model

    monkeypatch.setattr("deerflow.utils.oneshot_llm.create_chat_model", factory)
    return model


@pytest.fixture
def summarizer(monkeypatch, oneshot):
    """A test AppConfig in place of config.yaml, with both model factories stubbed."""
    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "models": [{"name": "stub", "use": "pkg:Cls", "model": "stub"}],
            "summarization": {"enabled": True},
            "memory": {"enabled": False},
        }
    )
    model = _Summarizer(prompts=[])
    monkeypatch.setattr("deerflow.agents.middlewares.summarization_middleware.create_chat_model", lambda *a, **k: model)
    # Tracing switched on as in a developer's .env; main() must switch it off. monkeypatch restores the values.
    for flag in ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING", "LANGFUSE_TRACING", "MONOCLE_TRACING"):
        monkeypatch.setenv(flag, "true")
    reset_tracing_config()
    set_app_config(config)
    try:
        yield model
    finally:
        reset_app_config()
        reset_tracing_config()


def _run_main(runner, monkeypatch, transcript: Path, out: Path, *extra: str) -> list[dict]:
    argv = ["runner.py", "--transcript", str(transcript), "--out", str(out), "--questions", "6", "--also-uncompacted", "--policies", "msgs10", *extra]
    monkeypatch.setattr(sys, "argv", argv)
    runner.main()
    (card,) = out.glob("scorecard-*.json")
    return json.loads(card.read_text(encoding="utf-8"))


def test_main_scores_every_policy_on_one_question_set(bench, summarizer, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    by_policy = {row["policy"]: row for row in card}
    assert set(by_policy) == {"uncompacted", "msgs10"}
    assert by_policy["uncompacted"]["recall_pct"] == 100.0
    assert by_policy["msgs10"]["recall_pct"] == 100.0
    assert by_policy["msgs10"]["after_tokens"] < by_policy["msgs10"]["before_tokens"]
    assert summarizer.prompts  # the production middleware called the summary model
    (questions,) = (tmp_path / "out").glob("questions-*.json")
    assert len(json.loads(questions.read_text(encoding="utf-8"))) == 6
    assert len(list((tmp_path / "out").glob("scorecard-*.md"))) == 1

    (run,) = (tmp_path / "out").glob("run-*.json")
    metadata = json.loads(run.read_text(encoding="utf-8"))
    assert metadata["transcript_sha256"] == hashlib.sha256(transcript.read_bytes()).hexdigest()
    assert metadata["transcript_source"] == {"synthetic": True, "generator": {"n_turns": 60, "seed": 7}}
    assert metadata["default_model"] == {"name": "stub", "model": "stub"}
    assert metadata["summarization"]["enabled"] is True
    assert re.fullmatch(r"[0-9a-f]{40}", metadata["git"]["revision"])
    assert metadata["policies"] == {"uncompacted": {}, "msgs10": {"keep": ["messages", 10]}}
    assert metadata["questions_written"] == 6
    assert set(metadata["prompt_sha256"]) == {"question", "answer", "judge"}

    tracing = get_tracing_config()  # rebuilt by main() from the flags it set
    assert not (tracing.langsmith.enabled or tracing.langfuse.enabled or tracing.monocle.enabled)
    assert all(os.environ[flag] == "false" for flag in runner._TRACING_FLAGS)


def test_cached_results_are_reused_only_for_the_same_code(bench, summarizer, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)
    state = {"revision": "a" * 40, "dirty": False, "worktree_sha256": "0" * 64}
    monkeypatch.setattr(runner, "_git_state", lambda: dict(state))

    _run_main(runner, monkeypatch, transcript, tmp_path / "out")
    calls = len(summarizer.prompts)
    _run_main(runner, monkeypatch, transcript, tmp_path / "out")
    assert len(summarizer.prompts) == calls  # same code: msgs10 came from the cache

    state["worktree_sha256"] = "1" * 64  # an uncommitted edit
    for card in (tmp_path / "out").glob("scorecard-*"):
        card.unlink()  # _run_main expects one scorecard
    _run_main(runner, monkeypatch, transcript, tmp_path / "out")
    assert len(summarizer.prompts) > calls  # new code: msgs10 was compacted again
    assert len(list((tmp_path / "out").glob("questions-*.json"))) == 1  # the exam is kept


def test_repetitions_and_evaluator_sampling_come_from_the_config(bench, summarizer, oneshot, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"protocol": "test-v1", "repetitions": 2, "evaluator": {"temperature": 0, "seed": 7, "max_retries": 1}}), encoding="utf-8")

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out", "--config", str(config))

    for row in card:
        assert row["repetitions"] == 2 and len(row["recall_pct_runs"]) == 2 and len(row["scores"]) == 2
        assert row["recall_pct_min"] == row["recall_pct_max"] == row["recall_pct"] == 100.0
    assert len(list((tmp_path / "out").glob("policy-msgs10-*-r*.json"))) == 2
    # Question writer (16000), answerer (400) and judge (300) all get the fixed sampling.
    assert {o["max_tokens"] for o in oneshot.overrides} == {16000, 400, 300}
    assert all(o["temperature"] == 0 and o["seed"] == 7 and o["max_retries"] == 1 for o in oneshot.overrides)
    (run,) = (tmp_path / "out").glob("run-*.json")
    metadata = json.loads(run.read_text(encoding="utf-8"))
    assert metadata["protocol"] == "test-v1" and metadata["repetitions"] == 2
    assert metadata["evaluator"] == {"temperature": 0, "seed": 7, "max_retries": 1}
    assert metadata["summary_model"] == {"name": "stub", "model": "stub"}
    assert "(100.0-100.0, n=2)" in next((tmp_path / "out").glob("scorecard-*.md")).read_text(encoding="utf-8")


def test_lossy_summary_lowers_policy_recall_only(bench, summarizer, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    summarizer.forget = True
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    by_policy = {row["policy"]: row for row in card}
    assert by_policy["uncompacted"]["recall_pct"] == 100.0
    # Every planted code (turns 0, 10, ..., 50) lies before the last ten messages.
    assert by_policy["msgs10"]["recall_pct"] == 0.0


def test_unlabelled_transcript_is_recorded_as_not_synthetic_without_its_text(bench, summarizer, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    # The shape real.py writes: thread provenance plus an old summary, which is dataset text.
    header = {"thread_id": "t-1", "checkpoint_count": 3, "first_checkpoint_id": "c-1", "last_checkpoint_id": "c-3", "latest_summary_text": "secret summary"}
    transcript = tmp_path / "real.json"
    transcript.write_text(json.dumps({**header, "messages": synthetic.synthetic_transcript(n_turns=60)}), encoding="utf-8")

    _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    (run,) = (tmp_path / "out").glob("run-*.json")
    text = run.read_text(encoding="utf-8")
    assert json.loads(text)["transcript_source"] == {"synthetic": False, "thread_id": "t-1", "checkpoint_count": 3, "first_checkpoint_id": "c-1", "last_checkpoint_id": "c-3"}
    assert "secret summary" not in text


def test_default_synthetic_transcript_plants_one_fact_per_default_question(bench):
    _runner, _fixtures, synthetic = bench
    text = json.dumps(synthetic.synthetic_transcript())
    assert len(_CODE.findall(text)) == 15


def test_load_transcript_cap_drops_dangling_tool_calls(bench, tmp_path):
    _runner, fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=40)

    capped = fixtures.load_transcript(transcript, cap_tokens=3000)

    assert capped and not getattr(capped[-1], "tool_calls", None)
    assert len(capped) < len(fixtures.load_transcript(transcript))


def test_tool_result_without_call_is_rejected(bench):
    _runner, fixtures, _synthetic = bench
    with pytest.raises(ValueError, match="no preceding tool call"):
        fixtures.to_langchain_messages([{"role": "tool", "tool_call_id": "c1", "content": "x"}])


# --- transcripts/real.py: rebuilding a thread from a real checkpoint database ---

_THREAD = "thread-1"


def _write_thread(db: Path, schema: type, turns: list[dict]) -> list[str]:
    """Run each update through a graph on ``schema`` checkpointed by SqliteSaver; return the checkpoint id after each turn."""
    conn = sqlite3.connect(db, check_same_thread=False)
    try:
        graph = StateGraph(schema)
        graph.add_node("noop", lambda state: {})
        graph.add_edge(START, "noop")
        graph.add_edge("noop", END)
        app = graph.compile(checkpointer=SqliteSaver(conn))
        config = {"configurable": {"thread_id": _THREAD}}
        ids = []
        for update in turns:
            app.invoke(update, config)
            ids.append(app.get_state(config).config["configurable"]["checkpoint_id"])
        return ids
    finally:
        conn.close()


def _compacted_thread() -> list[dict]:
    """Four turns: a tool round trip, a todo reminder, a compaction that drops the early messages, then an edit of a kept message."""
    return [
        {
            "messages": [
                SystemMessage("You are DeerFlow.", id="s0"),
                HumanMessage("Fix the CI job.", id="h1"),
                AIMessage("Looking.", id="a1", tool_calls=[{"id": "c1", "name": "terminal", "args": {"command": "make test"}}]),
                ToolMessage("exit 1", tool_call_id="c1", id="t1"),
            ]
        },
        {"messages": [HumanMessage("Update your todos.", name=TODO_REMINDER_MESSAGE_NAME, id="todo1"), AIMessage("Fixed in PR 42.", id="a2")]},
        # What compaction writes: every message removed, the kept ones re-added, and the summary.
        {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), SystemMessage("You are DeerFlow.", id="s0"), AIMessage("Fixed in PR 42.", id="a2")], "summary_text": "CI fixed in PR 42."},
        {"messages": [AIMessage("Fixed in PR 43.", id="a2"), HumanMessage("Ship it.", id="h3"), AIMessage("Shipped.", id="a3")]},
    ]


@pytest.fixture
def real(bench):
    return importlib.import_module("transcripts.real")


def test_real_transcript_restores_compacted_history(real, bench, monkeypatch, tmp_path):
    _runner, fixtures, _synthetic = bench
    db = tmp_path / "deerflow.db"
    ids = _write_thread(db, ThreadState, _compacted_thread())
    db_sha = hashlib.sha256(db.read_bytes()).hexdigest()
    out = tmp_path / "runs" / "real.json"

    monkeypatch.setattr(sys, "argv", ["real.py", str(db), _THREAD, str(out)])
    real.main()

    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["thread_id"] == _THREAD and data["last_checkpoint_id"] == ids[-1]
    assert data["compactions_seen"] == 1 and data["latest_summary_text"] == "CI fixed in PR 42."
    assert data["live_message_count"] == 4  # s0, a2, h3, a3: the live state lost the early turn
    # The file loads as a benchmark transcript: messages compaction removed are back, in first-seen
    # order, the todo reminder is gone, and an edited message keeps its place with its newest content.
    messages = fixtures.load_transcript(out)
    assert [m.id for m in messages] == ["s0", "h1", "a1", "t1", "a2", "h3", "a3"]
    assert messages[4].content == "Fixed in PR 43."
    assert messages[2].tool_calls[0]["id"] == "c1"
    assert hashlib.sha256(db.read_bytes()).hexdigest() == db_sha  # opened read-only


def test_real_transcript_until_pins_the_snapshot(real, tmp_path):
    db = tmp_path / "deerflow.db"
    ids = _write_thread(db, ThreadState, _compacted_thread())
    saver = real.open_saver(db)
    try:
        pinned = real.reconstruct_thread(saver, _THREAD, until_checkpoint_id=ids[1])
        with pytest.raises(ValueError, match="not found"):
            real.reconstruct_thread(saver, _THREAD, until_checkpoint_id="no-such-checkpoint")
    finally:
        saver.conn.close()

    assert pinned["last_checkpoint_id"] == ids[1] and pinned["compactions_seen"] == 0
    assert [m.id for m in pinned["messages"]] == ["s0", "h1", "a1", "t1", "a2"]
    assert pinned["messages"][-1].content == "Fixed in PR 42."


def test_real_transcript_rejects_delta_checkpoints(real, tmp_path):
    # Delta mode versions the messages channel without storing the list; this must not become an empty transcript.
    db = tmp_path / "deerflow.db"
    _write_thread(db, DeltaThreadState, _compacted_thread())
    saver = real.open_saver(db)
    try:
        with pytest.raises(ValueError, match="checkpoint_channel_mode: full"):
            real.reconstruct_thread(saver, _THREAD)
    finally:
        saver.conn.close()


def test_real_transcript_needs_an_existing_database_and_thread(real, tmp_path):
    with pytest.raises(FileNotFoundError):
        real.open_saver(tmp_path / "missing.db")
    db = tmp_path / "deerflow.db"
    _write_thread(db, ThreadState, _compacted_thread())
    saver = real.open_saver(db)
    try:
        with pytest.raises(ValueError, match="no root checkpoints"):
            real.reconstruct_thread(saver, "other-thread")
    finally:
        saver.conn.close()
