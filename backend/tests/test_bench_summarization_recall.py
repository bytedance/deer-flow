"""Offline tests for scripts/benchmark/summarization_recall: a real ChatOpenAI on a fake transport, no developer config."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import httpx
import openai
import pytest
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from deerflow.agents.middlewares.todo_middleware import TODO_REMINDER_MESSAGE_NAME
from deerflow.agents.thread_state import DeltaThreadState, ThreadState
from deerflow.config.app_config import AppConfig, get_app_config, reset_app_config, set_app_config
from deerflow.config.tracing_config import get_tracing_config, reset_tracing_config

pytestmark = pytest.mark.benchmark

_BENCH_DIR = Path(__file__).resolve().parents[1] / "scripts" / "benchmark" / "summarization_recall"
# The benchmark scripts import each other as top-level modules (``from fixtures import ...``).
_BENCH_MODULES = ("runner", "fixtures", "policies", "report", "transcripts", "transcripts.synthetic", "transcripts.real")
_CODE = re.compile(r"region (\d+) is (Z\d+)")
_TEST_CONFIG = {
    "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
    "models": [{"name": "stub", "use": "langchain_openai:ChatOpenAI", "model": "stub", "base_url": "https://llm.invalid/v1", "api_key": "offline-test-key", "use_responses_api": False}],
    "summarization": {"enabled": True},
    "memory": {"enabled": False},
}
# On the 60-turn synthetic transcript, an 8,000-token tail starts at step 47: the deploy codes of
# regions 0-4 come before it and region 5's code is in it, so six questions fill 5 + 1.
_TEST_EXAM = {"tail_tokens": 8000, "n_tail": 1, "n_brief": 1}


class _Endpoint:
    """OpenAI chat-completions endpoint under the real ChatOpenAI client, as an httpx transport handler.

    A request with no system message is the summary prompt: it keeps every planted deploy code it is
    shown, unless ``forget``, with ``filler`` between codes. The question writer, answerer and judge
    are told apart by their system prompts. ``edit_questions`` rewrites the question writer's list
    before it is sent, and ``judge_reply`` replaces every judge reply. ``fail_status`` answers every
    request with that error.
    """

    def __init__(self) -> None:
        self.prompts: list[str] = []  # summary prompts
        self.requests: list[dict] = []  # decoded payloads of the question, answer and judge calls
        self.forget = False
        self.filler = ""
        self.edit_questions = None  # callable: the question list -> what the writer replies, as JSON
        self.judge_reply: str | None = None
        self.fail_status: int | None = None
        self.attempts = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        if self.fail_status is not None:
            return httpx.Response(self.fail_status, json={"error": {"message": "injected", "type": "server_error"}})
        body = json.loads(request.content)
        messages = body["messages"]
        system = next((m["content"] for m in messages if m["role"] == "system"), None)
        if system is None:
            prompt = "\n".join(m["content"] for m in messages)
            self.prompts.append(prompt)
            codes = {} if self.forget else dict(_CODE.findall(prompt))
            out = f"\n{self.filler}".join(f"The deploy code for region {r} is {c}." for r, c in sorted(codes.items(), key=lambda kv: int(kv[0]))) or "No codes."
        else:
            self.requests.append(body)
            out = self._oneshot(system, messages[-1]["content"])
            if self.judge_reply is not None and system.startswith("Score this answer"):
                out = self.judge_reply
            if self.edit_questions is not None and system.startswith("You are building a factual recall exam"):
                out = json.dumps(self.edit_questions(json.loads(out)))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-bench",
                "object": "chat.completion",
                "created": 0,
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": out}, "finish_reason": "stop"}],
            },
        )

    @staticmethod
    def _oneshot(system: str, user: str) -> str:
        if system.startswith("You are building a factual recall exam"):
            return json.dumps([{"q": f"What is the deploy code for region {r}?", "gold": c, "where": f"region {r} is {c}"} for r, c in _CODE.findall(user)])
        if system.startswith("You are an AI agent resuming"):
            asked = re.search(r"region (\d+)\?", user)
            found = asked and re.search(rf"region {asked.group(1)} is (Z\d+)", system)
            return found.group(1) if found else "NOT IN CONTEXT; unknown"
        if system.startswith("Score this answer"):
            gold = re.search(r"^GOLD: (\S+)", system, re.M).group(1)
            return json.dumps({"score": 2 if gold in user else 0, "why": "stub"})
        raise AssertionError(f"unexpected prompt: {system[:80]!r}")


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


def _sync_call(request: httpx.Request) -> httpx.Response:
    raise AssertionError("a model call used the sync client, which Ctrl+C cannot interrupt")


@pytest.fixture
def llm(monkeypatch):
    """A test AppConfig in place of config.yaml whose model is a real ChatOpenAI on a fake transport."""
    endpoint = _Endpoint()
    # Every call must go through the async client: asyncio.run cancels it on Ctrl+C, while a
    # blocking sync read cannot be interrupted on Windows.
    sync_client = httpx.Client(transport=httpx.MockTransport(_sync_call))
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(endpoint))
    model = {**_TEST_CONFIG["models"][0], "http_client": sync_client, "http_async_client": async_client}
    config = AppConfig.model_validate({**_TEST_CONFIG, "models": [model]})
    # Tracing switched on as in a developer's .env; main() must switch it off. monkeypatch restores the values.
    for flag in ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING", "LANGFUSE_TRACING", "MONOCLE_TRACING"):
        monkeypatch.setenv(flag, "true")
    reset_tracing_config()
    set_app_config(config)
    try:
        yield endpoint
    finally:
        reset_app_config()
        reset_tracing_config()
        sync_client.close()
        asyncio.run(async_client.aclose())


def _write_config(path: Path, **overrides) -> Path:
    config = {"protocol": "test-v2", "repetitions": 1, "evaluator": {"temperature": 0, "seed": None, "max_retries": 2}, "exam": dict(_TEST_EXAM), **overrides}
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _run_main(runner, monkeypatch, transcript: Path, out: Path, *extra: str) -> list[dict]:
    if "--config" not in extra:
        extra = (*extra, "--config", str(_write_config(transcript.with_name("config.json"))))
    argv = ["runner.py", "--transcript", str(transcript), "--out", str(out), "--questions", "6", "--also-uncompacted", "--policies", "msgs10", *extra]
    monkeypatch.setattr(sys, "argv", argv)
    runner.main()
    (card,) = out.glob("scorecard-*.json")
    return json.loads(card.read_text(encoding="utf-8"))


def test_main_scores_every_policy_on_one_question_set(bench, llm, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    by_policy = {row["policy"]: row for row in card}
    assert set(by_policy) == {"uncompacted", "msgs10"}
    assert by_policy["uncompacted"]["recall_pct"] == 100.0
    assert by_policy["msgs10"]["recall_pct"] == 100.0
    assert by_policy["msgs10"]["after_tokens"] < by_policy["msgs10"]["before_tokens"]
    assert llm.prompts  # the production middleware called the summary model
    (questions,) = (tmp_path / "out").glob("questions-*.json")
    exam = json.loads(questions.read_text(encoding="utf-8"))
    assert [q["id"] for q in exam] == [f"q0{i}" for i in range(1, 7)]
    assert [q["region"] for q in exam] == ["before"] * 5 + ["tail"]  # regions 0-4, then region 5 after step 47
    assert all(q["msg_id"] == f"msg-{q['msg']}" for q in exam)
    for row in card:
        assert row["recall_pct_before"] == row["recall_pct_tail"] == 100.0
    assert by_policy["msgs10"]["before_kept_verbatim"] == 0
    (md,) = (tmp_path / "out").glob("scorecard-*.md")
    assert "| before tail | tail |" in md.read_text(encoding="utf-8")
    # Only the question writer sees the kept-tail marker, once, before step 47.
    writer = [r for r in llm.requests if r["messages"][0]["content"].startswith("You are building a factual recall exam")]
    (writer_text,) = [r["messages"][-1]["content"] for r in writer]
    assert writer_text.count(runner.TAIL_MARKER) == 1
    assert f"{runner.TAIL_MARKER}\n\n[assistant] Working on step 47." in writer_text
    assert "5 questions whose answer is before" in writer[0]["messages"][0]["content"]
    assert not any(runner.TAIL_MARKER in m["content"] for r in llm.requests if r not in writer for m in r["messages"])

    (run,) = (tmp_path / "out").glob("run-*.json")
    metadata = json.loads(run.read_text(encoding="utf-8"))
    assert metadata["transcript_sha256"] == hashlib.sha256(transcript.read_bytes()).hexdigest()
    assert metadata["transcript_source"] == {"synthetic": True, "generator": {"n_turns": 60, "seed": 7}}
    assert metadata["default_model"] == {"name": "stub", "model": "stub"}
    assert metadata["profile_model"] == {"name": "stub", "use": "langchain_openai:ChatOpenAI", "model": "stub", "context_window": None, "profile": None}
    assert metadata["summarization"]["enabled"] is True
    assert re.fullmatch(r"[0-9a-f]{40}", metadata["git"]["revision"])
    assert metadata["policies"] == {"uncompacted": {}, "msgs10": {"keep": ["messages", 10]}}
    assert metadata["questions_written"] == 6
    assert metadata["questions_by_region"] == {"before": 5, "tail": 1}
    assert metadata["questions_sha256"] == hashlib.sha256(json.dumps(exam, sort_keys=True).encode("utf-8")).hexdigest()
    assert metadata["exam"] == _TEST_EXAM
    assert metadata["kept_tail"]["start"] == 96 and metadata["kept_tail"]["tokens"] >= _TEST_EXAM["tail_tokens"]
    assert set(metadata["prompt_sha256"]) == {"question", "answer", "judge"}

    tracing = get_tracing_config()  # rebuilt by main() from the flags it set
    assert not (tracing.langsmith.enabled or tracing.langfuse.enabled or tracing.monocle.enabled)
    assert all(os.environ[flag] == "false" for flag in runner._TRACING_FLAGS)


def test_existing_out_folder_is_refused_without_resume(bench, llm, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)
    out = tmp_path / "out"
    out.mkdir()

    with pytest.raises(SystemExit) as stopped:
        _run_main(runner, monkeypatch, transcript, out)

    assert stopped.value.code != 0
    assert f"--out folder already exists: {out}" in str(stopped.value.code)
    assert not llm.prompts and not llm.requests and not any(out.iterdir())  # stopped before any model call or write


def test_cached_results_are_reused_only_for_the_same_code(bench, llm, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)
    state = {"revision": "a" * 40, "dirty": False, "worktree_sha256": "0" * 64}
    monkeypatch.setattr(runner, "_git_state", lambda: dict(state))

    _run_main(runner, monkeypatch, transcript, tmp_path / "out")
    calls = len(llm.prompts)
    _run_main(runner, monkeypatch, transcript, tmp_path / "out", "--resume")
    assert len(llm.prompts) == calls  # same code: msgs10 came from the cache

    state["worktree_sha256"] = "1" * 64  # an uncommitted edit
    for card in (tmp_path / "out").glob("scorecard-*"):
        card.unlink()  # _run_main expects one scorecard
    _run_main(runner, monkeypatch, transcript, tmp_path / "out", "--resume")
    assert len(llm.prompts) > calls  # new code: msgs10 was compacted again
    assert len(list((tmp_path / "out").glob("questions-*.json"))) == 1  # the exam is kept

    # A new context window in the gitignored config.yaml, with the same code: fraction
    # retention resolves against it, so the cached results must not be reused.
    calls = len(llm.prompts)
    model = get_app_config().models[0].model_dump()  # keeps the fake-transport clients
    set_app_config(AppConfig.model_validate({**_TEST_CONFIG, "models": [{**model, "context_window": 128_000}]}))
    for card in (tmp_path / "out").glob("scorecard-*"):
        card.unlink()
    _run_main(runner, monkeypatch, transcript, tmp_path / "out", "--resume")
    assert len(llm.prompts) > calls
    assert len(list((tmp_path / "out").glob("questions-*.json"))) == 1


def test_repetitions_and_evaluator_sampling_come_from_the_config(bench, llm, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)
    config = tmp_path / "config.json"
    _write_config(config, protocol="test-v1", repetitions=2, evaluator={"temperature": 0, "seed": 7, "max_retries": 1})

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out", "--config", str(config))

    for row in card:
        assert row["repetitions"] == 2 and len(row["recall_pct_runs"]) == 2 and len(row["scores"]) == 2
        assert row["recall_pct_min"] == row["recall_pct_max"] == row["recall_pct"] == 100.0
    assert len(list((tmp_path / "out").glob("policy-msgs10-*-r*.json"))) == 2
    # The requests ChatOpenAI sent: question writer (16000), answerer (400) and judge (300) all carry the fixed sampling.
    assert {r["max_completion_tokens"] for r in llm.requests} == {16000, 400, 300}
    assert all(r["temperature"] == 0 and r["seed"] == 7 and r["model"] == "stub" for r in llm.requests)
    (run,) = (tmp_path / "out").glob("run-*.json")
    metadata = json.loads(run.read_text(encoding="utf-8"))
    assert metadata["protocol"] == "test-v1" and metadata["repetitions"] == 2
    assert metadata["evaluator"] == {"temperature": 0, "seed": 7, "max_retries": 1}
    assert metadata["summary_model"] == {"name": "stub", "model": "stub"}
    assert "(100.0-100.0, n=2)" in next((tmp_path / "out").glob("scorecard-*.md")).read_text(encoding="utf-8")


def test_evaluator_max_retries_reaches_the_client(bench, llm, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)
    config = tmp_path / "config.json"
    _write_config(config, evaluator={"max_retries": 1})
    llm.fail_status = 500

    with pytest.raises(openai.InternalServerError):
        _run_main(runner, monkeypatch, transcript, tmp_path / "out", "--config", str(config))

    assert llm.attempts == 2  # the question writer's first try and one retry


def test_lossy_summary_lowers_policy_recall_only(bench, llm, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    llm.forget = True
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    by_policy = {row["policy"]: row for row in card}
    assert by_policy["uncompacted"]["recall_pct"] == 100.0
    # Every planted code (turns 0, 10, ..., 50) lies before the last ten messages.
    assert by_policy["msgs10"]["recall_pct"] == 0.0


@pytest.mark.parametrize(
    ("reply", "score"),
    [
        ("The answer looks right.", 0),  # not JSON
        ('{"verdict": "good"}', 0),  # no score
        ('[{"score": 2}]', 0),  # a list, not an object
        ('{"score": "good"}', 0),
        ('{"score": null}', 0),
        ('{"score": 5}', 0),  # outside 0-2, which would push recall past 100%
        ('{"score": "2"}', 2),  # a number sent as a string still counts
    ],
)
def test_malformed_judge_reply_is_scored_without_stopping_the_run(bench, llm, monkeypatch, tmp_path, reply, score):
    runner, _fixtures, synthetic = bench
    llm.judge_reply = reply
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    assert {s for row in card for run in row["scores"] for s in run} == {score}
    assert {row["recall_pct"] for row in card} == {50.0 * score}


def _break_first(item: dict) -> object:
    return {k: v for k, v in item.items() if k != "gold"}


@pytest.mark.parametrize(
    "broken",
    [
        _break_first,  # no gold
        lambda item: {**item, "q": "  "},  # blank question
        lambda item: {**item, "gold": None},
        lambda item: item["q"],  # a bare string, not an object
        lambda item: {**item, "where": "a quote that is nowhere in the transcript"},
        lambda item: {**item, "gold": "Z0000"},  # the quote does not contain the gold answer
        lambda item: {k: v for k, v in item.items() if k != "where"},
    ],
)
def test_malformed_questions_are_dropped_before_caching(bench, llm, monkeypatch, tmp_path, capsys, broken):
    runner, _fixtures, synthetic = bench
    llm.edit_questions = lambda qs: [broken(qs[0]), *qs[1:]]
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    (questions,) = (tmp_path / "out").glob("questions-*.json")
    cached = json.loads(questions.read_text(encoding="utf-8"))
    assert len(cached) == 5 and all(q["q"].strip() and q["gold"].strip() for q in cached)
    assert all(len(run) == 5 for row in card for run in row["scores"])
    (run,) = (tmp_path / "out").glob("run-*.json")
    assert json.loads(run.read_text(encoding="utf-8"))["questions_written"] == 5
    err = capsys.readouterr().err
    assert "5 of 6 questions" in err and "warning: dropped questions: 1 " in err


@pytest.mark.parametrize(
    "reply",
    [
        lambda qs: {"questions": qs},  # an object, not a list
        lambda qs: [_break_first(q) for q in qs],  # nothing usable left
    ],
)
def test_unusable_question_set_stops_the_run_without_caching_it(bench, llm, monkeypatch, tmp_path, reply):
    runner, _fixtures, synthetic = bench
    llm.edit_questions = reply
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    with pytest.raises(ValueError, match="question writer"):
        _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    assert not list(tmp_path.glob("out/questions-*.json"))  # a rerun asks the writer again
    assert not llm.prompts  # stopped before any compaction call


def test_answerer_reads_the_summary_as_durable_context_renders_it(bench, llm, monkeypatch, tmp_path):
    runner, _fixtures, synthetic = bench
    # One summary step, so the padded summary is never shortened as carry between steps.
    config = get_app_config()
    set_app_config(config.model_copy(update={"summarization": config.summarization.model_copy(update={"trim_tokens_to_summarize": None})}))
    # Six codes 2,500 characters apart: past the 6,000-character render budget, which keeps the
    # first 4,000 characters (regions 0 and 1) and the last ~2,000 (region 5) and drops the middle.
    llm.filler = "x" * 2500
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    by_policy = {row["policy"]: row for row in card}
    assert by_policy["uncompacted"]["recall_pct"] == 100.0
    assert by_policy["msgs10"]["recall_pct"] == 50.0
    (policy_run,) = (tmp_path / "out").glob("policy-msgs10-*-r0.json")
    found = {re.search(r"region (\d+)\?", r["q"]).group(1) for r in json.loads(policy_run.read_text(encoding="utf-8"))["results"] if r["score"] == 2}
    assert found == {"0", "1", "5"}


def test_unlabelled_transcript_is_recorded_as_not_synthetic_without_its_text(bench, llm, monkeypatch, tmp_path):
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


def test_questions_on_the_first_user_message_are_capped(bench, llm, monkeypatch, tmp_path, capsys):
    runner, _fixtures, synthetic = bench
    brief = [{"q": f"What did the user ask ({i})?", "gold": "checklist", "where": "Work through the checklist"} for i in range(2)]
    llm.edit_questions = lambda qs: [*brief, *qs]
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)

    _run_main(runner, monkeypatch, transcript, tmp_path / "out")

    (questions,) = (tmp_path / "out").glob("questions-*.json")
    exam = json.loads(questions.read_text(encoding="utf-8"))
    assert sum(q["gold"] == "checklist" for q in exam) == 1  # n_brief
    assert len(exam) == 6 and [q["region"] for q in exam] == ["before"] * 5 + ["tail"]
    assert "1 over the first-message cap" in capsys.readouterr().err


def test_a_policy_tail_longer_than_the_exam_tail_is_reported(bench, llm, monkeypatch, tmp_path, capsys):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)
    # A 1,500-token tail holds no deploy code, so the exam fills its tail slot from before it.
    config = _write_config(tmp_path / "config.json", exam={**_TEST_EXAM, "tail_tokens": 1500})

    card = _run_main(runner, monkeypatch, transcript, tmp_path / "out", "--config", str(config), "--policies", "msgs20")

    by_policy = {row["policy"]: row for row in card}
    assert by_policy["uncompacted"]["recall_pct_tail"] is None
    # msgs20 keeps steps 50-59 word for word, region 5's code among them.
    assert by_policy["msgs20"]["before_kept_verbatim"] == 1
    (policy_run,) = (tmp_path / "out").glob("policy-msgs20-*-r0.json")
    kept = [r["gold"] for r in json.loads(policy_run.read_text(encoding="utf-8"))["results"] if r["kept_verbatim"]]
    assert len(kept) == 1
    err = capsys.readouterr().err
    assert "6 questions before the kept tail and 0 in it" in err
    assert "policy msgs20 kept 1 question(s) before the exam's kept tail word for word" in err


@pytest.mark.parametrize(
    ("exam", "message"),
    [
        ({**_TEST_EXAM, "n_tail": 6}, "exam.n_tail"),  # no question left to test the summary
        ({**_TEST_EXAM, "tail_tokens": 0}, "exam.tail_tokens"),
        ({**_TEST_EXAM, "n_brief": True}, "exam.n_brief"),
        ({**_TEST_EXAM, "tail_tokens": 10**7}, "covers the whole transcript"),
    ],
)
def test_unusable_exam_settings_stop_the_run_before_any_model_call(bench, llm, monkeypatch, tmp_path, exam, message):
    runner, _fixtures, synthetic = bench
    transcript = synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60)
    config = _write_config(tmp_path / "config.json", exam=exam)

    with pytest.raises(ValueError, match=message):
        _run_main(runner, monkeypatch, transcript, tmp_path / "out", "--config", str(config))

    assert not llm.requests and not llm.prompts


@pytest.mark.parametrize("tail_tokens", [300, 1200, 2500, 5000, 8000, 13000])
def test_kept_tail_starts_at_a_whole_turn_and_reaches_the_limit(bench, tmp_path, tail_tokens):
    runner, fixtures, synthetic = bench
    messages = fixtures.load_transcript(synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60))

    start = runner.kept_tail_start(messages, tail_tokens)

    assert messages[start].type == "ai"  # never splits a tool call from its result
    assert runner.count_tokens_approximately(messages[start:]) >= tail_tokens
    assert runner.count_tokens_approximately(messages[start + 2 :]) < tail_tokens  # no more than one turn past the limit


def test_eliding_the_kept_tail_marker_stops_question_writing(bench, tmp_path):
    runner, fixtures, synthetic = bench
    messages = fixtures.load_transcript(synthetic.write_synthetic_transcript(tmp_path / "t.json", n_turns=60))

    with pytest.raises(ValueError, match="removed the kept-tail marker"):
        runner.serialize_for_exam(messages, char_cap=2000, tail_start=60)  # the marker sits in the elided middle
    assert runner.TAIL_MARKER not in runner.serialize_for_exam(messages, char_cap=2000)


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


def _write_thread(db: Path, schema: type, turns: list[dict], resume_from: dict[int, int] | None = None) -> list[str]:
    """Run each update through a graph on ``schema`` checkpointed by SqliteSaver; return the checkpoint id after each turn.

    ``resume_from`` maps a turn to an earlier turn whose checkpoint it continues, as a rollback does.
    """
    conn = sqlite3.connect(db, check_same_thread=False)
    try:
        graph = StateGraph(schema)
        graph.add_node("noop", lambda state: {})
        graph.add_edge(START, "noop")
        graph.add_edge("noop", END)
        app = graph.compile(checkpointer=SqliteSaver(conn))
        config = {"configurable": {"thread_id": _THREAD}}
        ids = []
        for i, update in enumerate(turns):
            parent = (resume_from or {}).get(i)
            app.invoke(update, config if parent is None else {"configurable": {**config["configurable"], "checkpoint_id": ids[parent]}})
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


def test_real_transcript_skips_a_rolled_back_branch(real, tmp_path):
    db = tmp_path / "deerflow.db"
    cancelled = {"messages": [HumanMessage("Drop the table.", id="hx"), AIMessage("Dropping.", id="ax")], "summary_text": "Dropped the table."}
    resumed = {"messages": [HumanMessage("Ship it.", id="h3")]}
    # Turn 3 resumes from turn 1's checkpoint, leaving the cancelled turn 2 on a dead branch.
    ids = _write_thread(db, ThreadState, [*_compacted_thread()[:2], cancelled, resumed], resume_from={3: 1})
    saver = real.open_saver(db)
    try:
        head = real.reconstruct_thread(saver, _THREAD)
        dead = real.reconstruct_thread(saver, _THREAD, until_checkpoint_id=ids[2])
    finally:
        saver.conn.close()

    assert head["last_checkpoint_id"] == ids[3]
    assert [m.id for m in head["messages"]] == ["s0", "h1", "a1", "t1", "a2", "h3"]
    assert head["compactions_seen"] == 0 and head["latest_summary_text"] is None
    # Pinning the dead branch's checkpoint rebuilds that branch, without the resumed turn.
    assert [m.id for m in dead["messages"]] == ["s0", "h1", "a1", "t1", "a2", "hx", "ax"]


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


def test_real_transcript_opens_a_path_with_uri_characters_read_only(real, tmp_path):
    # Unescaped, '#' ends the path in a SQLite URI: the read-only flag is lost and another file opens.
    db = tmp_path / "dir #1" / "deer%20flow#2.db"
    db.parent.mkdir()
    ids = _write_thread(db, ThreadState, _compacted_thread())

    def files():  # the database's own WAL sidecars come and go with a read-only reader
        return sorted(p for p in tmp_path.rglob("*") if not p.name.startswith(f"{db.name}-"))

    before = files()
    saver = real.open_saver(db)
    try:
        assert real.reconstruct_thread(saver, _THREAD)["last_checkpoint_id"] == ids[-1]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            saver.conn.execute("CREATE TABLE probe (x)")
    finally:
        saver.conn.close()
    assert files() == before  # no stray database file was created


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
