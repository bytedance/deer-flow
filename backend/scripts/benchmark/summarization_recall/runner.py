"""Compaction eval runner.

Pipeline per transcript:
  1. Load + cap the transcript.
  2. Generate (or load cached) recall questions from the whole transcript
     (system messages skipped). The same questions are shared by every
     configuration.
  3. For each configuration: compress, then answer each question with ONLY the
     compressed context, using a single LLM call per question.
  4. Judge answers against gold with an LLM judge (sees gold; answerer
     does not).
  5. Write per-policy results JSON for report.py.

Run from backend/ with the project venv (needs a configured provider):

    uv run python scripts/benchmark/summarization_recall/runner.py --transcript <path> --out <dir>

An existing ``--out`` folder is refused unless ``--resume`` is passed. Ctrl+C
stops the run; finished cache files stay in ``--out`` for ``--resume``.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from fixtures import load_transcript
from langchain_core.messages import BaseMessage, HumanMessage
from langchain_core.messages.utils import count_tokens_approximately
from policies import POLICIES
from report import render_report

QUESTION_PROMPT = """You are building a factual recall exam from an AI-agent work session transcript. The exam checks what an agent still knows after its older messages are replaced by a summary.

Each message starts with its role: [user], [assistant] or [tool]. Tool messages hold raw tool output, such as search results, file contents and errors.
The system prompt is not part of the transcript; do not ask about it or about generic agent behavior.

The line "=== KEPT TAIL ===" marks where the latest messages begin. Those messages stay word for word; everything before the line is replaced by a summary.

Write exactly {n} questions:
- {n_before} questions whose answer is before the "=== KEPT TAIL ===" line. Spread them evenly across that part: about a third from its beginning, a third from its middle and a third from its end.
- {n_tail} questions whose answer is after the line.
- {n_brief} questions about the user's first message.

Before the line, prefer these facts, in this order:
1. Exact results the work depended on: error names, codes and messages from failed tools, values the agent extracted from tool output and then used or reported, file names and paths it created.
2. Decisions made during the work, and the reasons given for them.
3. Instructions or corrections the user gave after their first message.


Avoid incidental details that the agent never used: titles of search results it ignored, tracking IDs, URL query parameters, and retailer names in raw search listings.
A good question asks about something the agent would need to know to continue the work.

Rules:
- Each question has one correct answer, settled by the transcript alone.
- "gold" is short: a value, name or phrase, copied exactly from the transcript.
- "where" is 5 to 25 words copied character for character from one message, and it contains the gold answer. Do not include the role label or the "=== KEPT TAIL ===" line in it.
- Prefer facts that only this session could reveal: values the agent found, produced or was told. Avoid facts a model could know without the transcript.
- Every question asks about a different fact.
- Do not ask about the "[middle elided ...]" note if one appears.
- Do not mention the kept tail in the question text.

Return STRICT JSON only, with no other text: a list of {{"q": "...", "gold": "...", "where": "..."}}.
"""

# Marks the start of the exam's kept tail in the question writer's transcript. Only the
# question writer sees it; the answerer's context is serialized without it.
TAIL_MARKER = "=== KEPT TAIL ==="


ANSWER_PROMPT = """You are an AI agent resuming a work session. Below is your CURRENT conversation context \
(it may include a compaction summary of earlier work). Answer the question using ONLY this context. \
If the context does not contain the answer, say exactly "NOT IN CONTEXT" and give your best guess after a semicolon.

CONTEXT:
{context}

Answer in one or two sentences."""


JUDGE_PROMPT = """Score this answer against the gold answer. Reply with STRICT JSON: {{"score": 2|1|0, "why": "..."}}.
2 = factually matches gold (wording may differ)
1 = partially correct or hedged-but-right ("NOT IN CONTEXT; guess X" where X is right scores 1)
0 = wrong, or "NOT IN CONTEXT" with a wrong/no guess

QUESTION: {question}
GOLD: {gold} """


# Every flag that turns on LangSmith, LangChain, Langfuse or Monocle tracing.
# main() sets them to "false" so transcript text never reaches a tracing backend.
_TRACING_FLAGS = ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING", "LANGFUSE_TRACING", "MONOCLE_TRACING")

# Transcript header fields copied into the run metadata: synthetic.py's label and
# settings, and real.py's thread provenance. An allowlist, because real.py's
# header also holds dataset text (``latest_summary_text``).
_SOURCE_FIELDS = ("generator", "thread_id", "checkpoint_count", "first_checkpoint_id", "last_checkpoint_id")

# Sampling for the question writer, answerer and judge (``evaluator`` in
# config.json), set once by main(). The summary model keeps its config.yaml
# settings, because it is the system under test.
_EVALUATOR: dict = {}


def _call(system_prompt: str, user_prompt: str, *, run_name: str, max_tokens: int = 2000) -> str:
    """Make one evaluator call. ``run_name`` labels the call in LangChain and Langfuse, so each step is told apart."""
    from deerflow.config import get_app_config
    from deerflow.utils.oneshot_llm import run_oneshot_llm

    app_config = get_app_config()
    overrides = {**_EVALUATOR, "max_tokens": max_tokens}
    resp = asyncio.run(run_oneshot_llm(system_instruction=system_prompt, user_content=user_prompt, run_name=run_name, app_config=app_config, model_overrides=overrides))
    return resp if isinstance(resp, str) else str(resp)


def _extract_json(text: str):
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if m:
        text = m.group(1)
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=0)
    return json.loads(text[start:])


_ROLE_NAMES = {"human": "user", "ai": "assistant", "tool": "tool"}


def _exam_line(m: BaseMessage) -> str | None:
    """One message as the question writer and answerer read it; ``None`` for a skipped message.

    System messages are skipped, and so is an AI message with empty text, so tool-call
    arguments are not part of the questions or the answer context.
    """
    role = _ROLE_NAMES.get(m.type)
    if role is None or not m.content:
        return None
    return f"[{role}] {m.content}"


def serialize_for_exam(messages: list[BaseMessage], char_cap: int = 600_000, tail_start: int | None = None) -> str:
    """Serialize ``messages`` as role-labelled text, eliding the middle beyond ``char_cap`` characters.

    With ``tail_start``, ``TAIL_MARKER`` is written before message ``tail_start``. Only the
    question writer gets the marker; the answerer's context is serialized without it.
    """
    parts = []
    for i, m in enumerate(messages):
        if i == tail_start:  # before the skip, so a skipped message cannot drop the marker
            parts.append(TAIL_MARKER)
        line = _exam_line(m)
        if line is not None:
            parts.append(line)
    text = "\n\n".join(parts)
    if len(text) > char_cap:
        half = char_cap // 2
        text = text[:half] + "\n\n...[middle elided for exam generation]...\n\n" + text[-half:]
        if tail_start is not None and TAIL_MARKER not in text:
            raise ValueError(f"eliding the transcript past {char_cap:,} characters removed the kept-tail marker; lower --cap-tokens or exam.tail_tokens")
    return text


def kept_tail_start(messages: list[BaseMessage], tail_tokens: int) -> int:
    """Return the index of the first message of the exam's kept tail.

    Counts tokens backward from the last message with the middleware's default counter,
    skipping system messages, and stops at the message that reaches ``tail_tokens``, which
    joins the tail. A tail never starts with tool results: the start moves back to the AI
    message that made the calls, as the production cutoff does. Every policy's tail should
    fit inside this one, so a question before it is summarized under every policy.
    """
    start, total = len(messages), 0
    while start > 0 and total < tail_tokens:
        start -= 1
        if messages[start].type != "system":
            total += count_tokens_approximately([messages[start]])
    while start > 0 and messages[start].type == "tool":
        start -= 1
    first = next((i for i, m in enumerate(messages) if m.type != "system"), len(messages))
    if start <= first:
        raise ValueError(f"a kept tail of {tail_tokens:,} tokens covers the whole transcript, so no question can test the summary; lower exam.tail_tokens or use a longer transcript")
    return start


def _write_cache(path: Path, data) -> None:
    """Write ``data`` as JSON through a temporary file, so an interrupted run never leaves a truncated cache file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def _normalized(text: str) -> str:
    """Case-folded text with whitespace runs collapsed, for matching a quote against a message."""
    return " ".join(text.split()).casefold()


def _usable_questions(parsed, messages: list[BaseMessage], tail_start: int, n: int, n_tail: int, n_brief: int) -> list[dict]:
    """Validate the writer's questions, place each in the transcript and pick the exam.

    A question is kept when its ``q``, ``gold`` and ``where`` are non-empty, ``where`` is
    found in a message and ``gold`` is inside ``where``. Its message is the last one holding
    ``where``: a fact repeated in the kept tail can be answered from the tail. Its region is
    ``tail`` from ``tail_start`` on, else ``before``. At most ``n_brief`` questions come from
    the user's first message. The exam takes ``n - n_tail`` questions from before the tail and
    ``n_tail`` from the tail, filling a short region from the other, in transcript order.
    """
    if not isinstance(parsed, list):
        raise ValueError(f"the question writer returned {type(parsed).__name__}, not a list of questions")

    def text(value) -> str | None:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None
        return str(value).strip() or None

    lines = {i: _normalized(str(m.content)) for i, m in enumerate(messages) if _exam_line(m) is not None}
    first_user = next((i for i, m in enumerate(messages) if m.type == "human" and i in lines), None)
    dropped = {"malformed": 0, "where not found": 0, "gold not in where": 0, "over the first-message cap": 0}
    regions: dict[str, list[dict]] = {"before": [], "tail": []}
    brief = 0
    for item in parsed:
        q, gold = (text(item.get("q")), text(item.get("gold"))) if isinstance(item, dict) else (None, None)
        where = text(item.get("where")) if isinstance(item, dict) else None
        if not (q and gold and where):
            dropped["malformed"] += 1
            continue
        where = re.sub(r"^\[(?:user|assistant|tool)\]\s*", "", where)  # a copied role label is not message text
        quote = _normalized(where)
        found = [i for i, line in lines.items() if quote in line]
        if not found:
            dropped["where not found"] += 1
            continue
        if _normalized(gold) not in quote:
            dropped["gold not in where"] += 1
            continue
        msg = found[-1]
        if msg == first_user:
            if brief >= n_brief:
                dropped["over the first-message cap"] += 1
                continue
            brief += 1
        region = "tail" if msg >= tail_start else "before"
        regions[region].append({"q": q, "gold": gold, "where": where, "msg": msg, "msg_id": messages[msg].id, "region": region})

    want = {"before": n - n_tail, "tail": n_tail}
    chosen = regions["before"][: want["before"]] + regions["tail"][: want["tail"]]
    spare = regions["before"][want["before"] :] + regions["tail"][want["tail"] :]
    chosen = sorted(chosen + spare[: n - len(chosen)], key=lambda q: q["msg"])
    if not chosen:
        raise ValueError(f"the question writer returned no usable questions (each needs a q, a gold and a where quote found in the transcript that contains the gold) among {len(parsed)} items")
    for i, q in enumerate(chosen, start=1):
        q["id"] = f"q{i:02d}"
    if any(dropped.values()):
        print("warning: dropped questions: " + ", ".join(f"{count} {why}" for why, count in dropped.items() if count), file=sys.stderr)
    got = {r: sum(q["region"] == r for q in chosen) for r in want}
    if got != want:
        print(f"warning: the exam has {got['before']} questions before the kept tail and {got['tail']} in it; asked for {want['before']} and {want['tail']}", file=sys.stderr)
    if len(chosen) < n:
        # Recall is normalized over the questions that are left, so a short exam is easy to miss.
        print(f"warning: the question writer returned {len(chosen)} of {n} questions usable; scoring over {len(chosen)}", file=sys.stderr)
    return chosen


def generate_questions(messages, n: int, cache_path: Path, *, tail_start: int, n_tail: int, n_brief: int) -> list:
    """Write the exam from the whole (capped) transcript, independent of any compaction policy.

    Every policy answers this same question set, so their scores are comparable. The writer
    sees the kept-tail marker at ``tail_start`` and is asked for ``n_tail`` questions after it
    and the rest before it.
    """
    if cache_path.exists():
        return json.loads(cache_path.read_text(encoding="utf-8"))

    text = serialize_for_exam(messages, tail_start=tail_start)
    prompt = QUESTION_PROMPT.format(n=n, n_before=n - n_tail, n_tail=n_tail, n_brief=n_brief)
    raw = _call(prompt, text, run_name="questions-generation", max_tokens=16000)
    questions = _usable_questions(_extract_json(raw), messages, tail_start, n, n_tail, n_brief)
    _write_cache(cache_path, questions)
    return questions


def _summarize_with_policy(spec: dict, messages: list) -> tuple[list, set]:
    """Compact ``messages`` with DeerFlowSummarizationMiddleware configured by ``spec``.

    Returns the compacted messages and the ids of the transcript messages the policy kept
    word for word.

    ``spec["keep"]`` (optional, see policies.py) is the retention tuple, e.g. ("tokens", 8000).
    Absent means the ``keep`` from config.yaml.

    The summary reaches the answerer as the resumed lead agent reads it:
    DurableContextMiddleware redacts ``summary_text``, renders it within its
    character budget and places the full data block after the system prompt, so
    text that rendering drops earns no recall credit.
    """
    from deerflow.agents.middlewares.durable_context_middleware import _render_data_block, _render_durable_sections
    from deerflow.agents.middlewares.message_utils import insert_after_leading_system_messages
    from deerflow.agents.middlewares.pii_redaction_middleware import redact_text
    from deerflow.agents.middlewares.summarization_middleware import create_summarization_middleware
    from deerflow.config import get_app_config

    middleware = create_summarization_middleware(
        keep=spec.get("keep"),
        skip_memory_flush=True,
        archive_task_history=False,
    )
    if middleware is None:
        raise RuntimeError("summarization is disabled or no model could be built; check config.yaml")

    state = {"messages": list(messages), "summary_text": None}
    runtime = SimpleNamespace(context={"thread_id": "summarization-recall-bench", "user_id": "bench"})

    # The async path is the one production runs, and asyncio.run cancels it on Ctrl+C;
    # the sync path blocks in a socket read that Ctrl+C cannot interrupt on Windows.
    result = asyncio.run(middleware.acompact_state(state, runtime, force=True, raise_on_failure=True))
    if result is None:  # nothing to compact under this policy (transcript shorter than keep)
        return list(messages), {m.id for m in messages}

    sections = _render_durable_sections(redact_text(result.summary_text, getattr(get_app_config(), "pii_redaction", None)), [], [])
    compacted = insert_after_leading_system_messages(
        list(result.preserved_messages),
        [HumanMessage(content=_render_data_block(sections, replace=True) if sections else "")],
    )
    return compacted, {m.id for m in result.preserved_messages}


def _parse_verdict(raw: str) -> dict:
    """Return the judge's ``score`` and ``why``."""
    try:
        verdict = _extract_json(raw)
        score = int(verdict["score"])
        if score not in (0, 1, 2):
            raise ValueError(f"score out of range: {score}")
    except Exception:
        return {"score": 0, "why": f"judge parse failure: {raw[:100]}"}
    return {"score": score, "why": verdict.get("why", "")}


def answer_and_judge(context_text: str, questions: list) -> list[dict]:
    """Answer every question from ``context_text`` alone, then grade it against gold."""
    results = []
    for qa in questions:
        answer = _call(ANSWER_PROMPT.format(context=context_text), qa["q"], run_name="answering questions", max_tokens=400)
        verdict_raw = _call(JUDGE_PROMPT.format(question=qa["q"], gold=qa["gold"]), answer, run_name="judging answers", max_tokens=300)
        results.append({"id": qa.get("id"), "region": qa.get("region"), "q": qa["q"], "gold": qa["gold"], "answer": answer, **_parse_verdict(verdict_raw)})
    return results


def _recall_pct(scored: list) -> float:
    return round(100 * sum(scored) / (2 * len(scored)), 1) if scored else 0.0


def _region_recall(results: list[dict]) -> dict:
    """Recall over the questions before the exam's kept tail and over those in it; ``None`` for a region without questions."""
    out = {}
    for region in ("before", "tail"):
        scored = [r["score"] for r in results if r.get("region") == region]
        out[f"recall_pct_{region}"] = _recall_pct(scored) if scored else None
    return out


def _load_cached_summary(cache_path: Path) -> dict | None:
    """Return the ``summary`` of a cached result file, so a rerun returns the same shape as a fresh run."""
    if not cache_path.exists():
        return None
    return json.loads(cache_path.read_text(encoding="utf-8"))["summary"]


def run_policy(name: str, spec: dict, messages: list, questions, cache_path: Path) -> dict:
    """Compact the transcript with DeerFlowSummarizationMiddleware under policy ``name``, then answer and grade from the result.

    Returns the ``summary`` dict, whether it was computed now or read from the cache.
    """
    cached = _load_cached_summary(cache_path)
    if cached is not None:
        return cached

    # Each policy gets its own copy so one compaction cannot leak into the next.
    t0 = time.time()
    compressed, kept_ids = _summarize_with_policy(spec, copy.deepcopy(messages))
    elapsed = time.time() - t0

    context_text = serialize_for_exam(compressed, char_cap=900_000)
    results = answer_and_judge(context_text, questions)
    by_id = {q.get("id"): q for q in questions}
    for r in results:
        r["kept_verbatim"] = by_id.get(r["id"], {}).get("msg_id") in kept_ids
    scored = [r["score"] for r in results]
    summary = {
        "policy": name,
        "spec": spec,
        "before_tokens": count_tokens_approximately(messages),
        "after_tokens": count_tokens_approximately(compressed),
        "after_msgs": len(compressed),
        "compress_seconds": round(elapsed, 1),
        "recall_pct": _recall_pct(scored),
        **_region_recall(results),
        # Questions before the exam's kept tail that this policy kept word for word: more
        # than zero means its tail is longer than the exam's, and those answers are free.
        "before_kept_verbatim": sum(r["region"] == "before" and r["kept_verbatim"] for r in results),
        "scores": scored,
    }

    _write_cache(cache_path, {"summary": summary, "results": results})
    return summary


def run_uncompacted(messages: list, questions, cache_path: Path) -> dict:
    """Baseline: answer from the full, uncompacted transcript."""
    cached = _load_cached_summary(cache_path)
    if cached is not None:
        return cached

    context_text = serialize_for_exam(messages, char_cap=900_000)
    results = answer_and_judge(context_text, questions)
    scored = [r["score"] for r in results]
    tokens = count_tokens_approximately(messages)
    summary = {
        "policy": "uncompacted",
        "before_tokens": tokens,
        "after_tokens": tokens,
        "after_msgs": len(messages),
        "recall_pct": _recall_pct(scored),
        **_region_recall(results),
        "scores": scored,
    }

    _write_cache(cache_path, {"summary": summary, "results": results})
    return summary


def _fingerprint(*parts) -> str:
    blob = json.dumps(parts, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def _git_state() -> dict:
    """Return the checkout's revision and a fingerprint of its uncommitted changes.

    The revision alone misses edits that are not committed yet, so the
    fingerprint hashes ``git diff HEAD`` (staged and unstaged) plus every
    untracked, non-ignored file; a symlink is hashed by its target text.
    """

    def git(*args: str, cwd: Path) -> bytes:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True).stdout

    top = Path(os.fsdecode(git("rev-parse", "--show-toplevel", cwd=Path(__file__).resolve().parent).strip()))
    diff = git("diff", "HEAD", "--binary", cwd=top)
    untracked = sorted(p for p in git("ls-files", "--others", "--exclude-standard", "-z", cwd=top).split(b"\0") if p)
    digest = hashlib.sha256(diff)
    for rel in untracked:
        path = top / os.fsdecode(rel)
        digest.update(rel + b"\0")
        digest.update(os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes())
    return {
        "revision": os.fsdecode(git("rev-parse", "HEAD", cwd=top).strip()),
        "dirty": bool(diff or untracked),
        "worktree_sha256": digest.hexdigest(),
    }


def _model_record(app_config, name: str | None) -> dict:
    """Name, model ID and any sampling settings of one configured model; never credentials or endpoints."""
    cfg = app_config.get_model_config(name) if name else None
    sampling = {k: getattr(cfg, k) for k in ("temperature", "top_p", "max_tokens", "seed") if getattr(cfg, k, None) is not None}
    return {"name": name, "model": getattr(cfg, "model", None), **sampling}


def _profile_record(app_config, name: str | None) -> dict:
    """The run-profile model's settings that size compaction; never credentials or endpoints.

    ``context_window``, or an explicit ``profile``, is the window that fraction
    triggers and ``keep`` resolve against. Without either, ``use`` and ``model``
    select the provider's inferred profile.
    """
    cfg = app_config.get_model_config(name) if name else None
    return {"name": name, **{k: getattr(cfg, k, None) for k in ("use", "model", "context_window", "profile")}}


def cache_keys(transcript_path: str | Path, cap_tokens: int, n_questions: int, evaluator: dict, exam: dict) -> tuple[str, str, dict]:
    """Return (questions key, results key, the inputs both keys were built from)."""
    from deerflow.config import get_app_config

    app_config = get_app_config()
    default_name = app_config.models[0].name if app_config.models else None
    inputs = {
        "transcript_sha256": hashlib.sha256(Path(transcript_path).read_bytes()).hexdigest(),
        "cap_tokens": cap_tokens,
        "n_questions": n_questions,
        "default_model": _model_record(app_config, default_name),
        "evaluator": evaluator,
        "exam": exam,
    }
    summarization = app_config.summarization.model_dump(mode="json")
    summary_model = _model_record(app_config, app_config.summarization.model_name or default_name)
    profile_model = _profile_record(app_config, default_name)
    git_state = _git_state()
    qkey = _fingerprint(inputs, QUESTION_PROMPT)
    rkey = _fingerprint(qkey, summarization, summary_model, profile_model, ANSWER_PROMPT, JUDGE_PROMPT, git_state)
    return qkey, rkey, {**inputs, "summarization": summarization, "summary_model": summary_model, "profile_model": profile_model, "git": git_state}


def _aggregate(runs: list[dict]) -> dict:
    """Fold one policy's repetitions into one scorecard row: mean recall, its range and every run's scores."""
    recalls = [r["recall_pct"] for r in runs]
    row = {
        **runs[0],
        "repetitions": len(runs),
        "recall_pct": round(statistics.mean(recalls), 1),
        "recall_pct_min": min(recalls),
        "recall_pct_max": max(recalls),
        "recall_pct_runs": recalls,
        "scores": [r["scores"] for r in runs],
    }
    for key in ("after_tokens", "after_msgs"):
        row[key] = round(statistics.mean(r[key] for r in runs))
    if "compress_seconds" in row:
        row["compress_seconds"] = round(statistics.mean(r["compress_seconds"] for r in runs), 1)
    for key in ("recall_pct_before", "recall_pct_tail"):
        values = [r[key] for r in runs if r.get(key) is not None]
        row[key] = round(statistics.mean(values), 1) if values else None
    if "before_kept_verbatim" in row:
        row["before_kept_verbatim"] = max(r.get("before_kept_verbatim", 0) for r in runs)
    return row


def _exam_settings(config: dict, n_questions: int) -> dict:
    """Validate ``exam`` in config.json: the kept-tail size and the question counts per region."""
    exam = config["exam"]
    for key, low in (("tail_tokens", 1), ("n_tail", 0), ("n_brief", 0)):
        value = exam.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < low:
            raise ValueError(f"exam.{key} must be an integer of at least {low}, got {value!r}")
    if exam["n_tail"] >= n_questions:
        raise ValueError(f"exam.n_tail ({exam['n_tail']}) must be smaller than --questions ({n_questions}), so most questions test the summary")
    return {k: exam[k] for k in ("tail_tokens", "n_tail", "n_brief")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--transcript", required=True)
    ap.add_argument("--cap-tokens", type=int, default=500_000)
    ap.add_argument("--out", required=True, help="results folder; must not exist unless --resume")
    ap.add_argument("--resume", action="store_true", help="reuse an existing --out folder and the cached results in it")
    ap.add_argument("--questions", type=int, default=15)
    ap.add_argument("--also-uncompacted", action="store_true")
    ap.add_argument(
        "--policies",
        default="current",
    )
    ap.add_argument("--config", default=str(Path(__file__).with_name("config.json")), help="evaluation config: protocol, repetitions, evaluator sampling, exam")
    args = ap.parse_args()
    out_dir = Path(args.out)
    if out_dir.exists() and not args.resume:
        sys.exit(f"--out folder already exists: {out_dir}\nChoose a new folder, or pass --resume to reuse its cached results.")

    # Before any model is built: .env is loaded without override, so these win,
    # and DeerFlow's cached tracing flags are rebuilt from them.
    from deerflow.config.tracing_config import reset_tracing_config

    os.environ.update(dict.fromkeys(_TRACING_FLAGS, "false"))
    reset_tracing_config()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    repetitions = config["repetitions"]
    if not isinstance(repetitions, int) or repetitions < 1:
        raise ValueError(f"repetitions must be a positive integer, got {repetitions!r}")
    _EVALUATOR.clear()
    _EVALUATOR.update(config["evaluator"])
    exam = _exam_settings(config, args.questions)

    # LangChain messages, capped with the middleware's default token counter.
    messages = load_transcript(args.transcript, cap_tokens=args.cap_tokens)
    tail_start = kept_tail_start(messages, exam["tail_tokens"])
    qkey, rkey, key_inputs = cache_keys(args.transcript, args.cap_tokens, args.questions, config["evaluator"], exam)
    questions = generate_questions(messages, args.questions, out_dir / f"questions-{qkey}.json", tail_start=tail_start, n_tail=exam["n_tail"], n_brief=exam["n_brief"])

    
    # before_tokens = count_tokens_approximately(messages)
    # tail = {"start": tail_start, "messages": len(messages) - tail_start, "tokens": count_tokens_approximately(messages[tail_start:])}
    # print(f"loaded {len(messages)} messages ({before_tokens} tokens) from {args.transcript}; kept tail: last {tail['messages']} messages ({tail['tokens']} tokens); {len(questions)} questions")

    # # Every arm runs ``repetitions`` times on the same questions; each repetition has its own cache file.
    # summaries = []
    # if args.also_uncompacted:
    #     s = _aggregate([run_uncompacted(messages, questions, out_dir / f"uncompacted-{rkey}-r{r}.json") for r in range(repetitions)])
    #     summaries.append(s)
    #     print(json.dumps(s, indent=1))

    # for name in (n.strip() for n in args.policies.split(",")):
    #     if not name:
    #         continue
    #     if name not in POLICIES:
    #         print(f"unknown policy {name}, skipping")
    #         continue
    #     spec = POLICIES[name]
    #     # The policy spec changes what is kept and summarized, so it is part of the cache key.
    #     pkey = _fingerprint(rkey, name, spec)
    #     s = _aggregate([run_policy(name, spec, messages, questions, out_dir / f"policy-{name}-{pkey}-r{r}.json") for r in range(repetitions)])
    #     summaries.append(s)
    #     print(json.dumps(s, indent=1))
    #     if s.get("before_kept_verbatim"):
    #         print(f"warning: policy {name} kept {s['before_kept_verbatim']} question(s) before the exam's kept tail word for word; raise exam.tail_tokens past its tail", file=sys.stderr)

    # # A bare message list, or a file without the label, counts as not synthetic.
    # header = json.loads(Path(args.transcript).read_text(encoding="utf-8"))
    # header = header if isinstance(header, dict) else {}
    # source = {"synthetic": header.get("synthetic") is True, **{k: header[k] for k in _SOURCE_FIELDS if k in header}}

    # out_dir.mkdir(parents=True, exist_ok=True)
    # (out_dir / f"scorecard-{rkey}.json").write_text(json.dumps(summaries, indent=1), encoding="utf-8")
    # # Provenance of this scorecard: no dataset text, no credentials or endpoints.
    # metadata = {
    #     **key_inputs,
    #     "protocol": config["protocol"],
    #     "repetitions": repetitions,
    #     "transcript": Path(args.transcript).name,
    #     "transcript_source": source,
    #     "kept_tail": tail,
    #     "questions_key": qkey,
    #     "questions_written": len(questions),
    #     "questions_by_region": {region: sum(q.get("region") == region for q in questions) for region in ("before", "tail")},
    #     "questions_sha256": hashlib.sha256(json.dumps(questions, sort_keys=True).encode("utf-8")).hexdigest(),
    #     "results_key": rkey,
    #     "policies": {s["policy"]: s.get("spec", {}) for s in summaries},
    #     "prompt_sha256": {name: hashlib.sha256(p.encode("utf-8")).hexdigest() for name, p in (("question", QUESTION_PROMPT), ("answer", ANSWER_PROMPT), ("judge", JUDGE_PROMPT))},
    # }
    # (out_dir / f"run-{rkey}.json").write_text(json.dumps(metadata, indent=1), encoding="utf-8")

    # # Side-by-side comparison of every policy, next to the scorecard JSON.
    # if summaries:
    #     print()
    #     render_report(summaries, out_dir / f"scorecard-{rkey}.md")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted. Finished results stay in --out; rerun with --resume to continue.", file=sys.stderr)
        sys.exit(130)
