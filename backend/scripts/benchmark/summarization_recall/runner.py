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

QUESTION_PROMPT = """You are building a factual recall exam from an AI-agent work session transcript.

Write {n} questions that test SPECIFIC, VERIFIABLE facts from the transcript below: identifiers (PR numbers, file paths, error messages, commit subjects), decisions and their reasons, user instructions, and outcomes. Rules:
- Every answer must appear literally in the transcript.
- No questions about the system prompt or generic behavior.
- Spread questions across the WHOLE span (early, middle, late).
- Prefer facts that matter for continuing the work (what was decided, what failed, what the user asked for).

Return STRICT JSON: a list of {{"q": "...", "gold": "...", "where": "<short quote locating the answer>"}}.
"""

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


def serialize_for_exam(messages: list[BaseMessage], char_cap: int = 600_000) -> str:
    _ROLE_NAMES = {"human": "user", "ai": "assistant", "tool": "tool"}
    parts = []
    for m in messages:
        role = _ROLE_NAMES.get(m.type)
        if role is None:  # system messages and anything else are skipped, as in the original
            continue
        c = m.content
        if not c:
            continue
        parts.append(f"[{role}] {c}")
    text = "\n\n".join(parts)
    if len(text) > char_cap:
        half = char_cap // 2
        text = text[:half] + "\n\n...[middle elided for exam generation]...\n\n" + text[-half:]
    return text


def _write_cache(path: Path, data) -> None:
    """Write ``data`` as JSON through a temporary file, so an interrupted run never leaves a truncated cache file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def _usable_questions(parsed, n: int) -> list[dict]:
    """Keep the first ``n`` validated questions that have a non-empty ``q`` and ``gold``."""
    
    if not isinstance(parsed, list):
        raise ValueError(f"the question writer returned {type(parsed).__name__}, not a list of questions")

    def text(value) -> str | None:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None
        return str(value).strip() or None

    usable = []
    for item in parsed:
        if isinstance(item, dict) and text(item.get("q")) and text(item.get("gold")):
            usable.append({**item, "q": text(item["q"]), "gold": text(item["gold"])})
    usable = usable[:n]
    if not usable:
        raise ValueError(f"the question writer returned no usable questions (each needs a non-empty q and gold) among {len(parsed)} items")
    if len(usable) < n:
        # Recall is normalized over the questions that are left, so a short exam is easy to miss.
        print(f"warning: the question writer returned {len(usable)} of {n} questions usable; scoring over {len(usable)}", file=sys.stderr)
    return usable


def generate_questions(messages, n: int, cache_path: Path) -> list:
    """Write the exam from the whole (capped) transcript, independent of any compaction policy.

    Every policy answers this same question set, so their scores are comparable.
    System messages are skipped by ``serialize_for_exam``.
    """
    if cache_path.exists():
        return json.loads(cache_path.read_text(encoding="utf-8"))

    text = serialize_for_exam(messages)
    raw = _call(QUESTION_PROMPT.format(n=n), text, run_name="questions-generation", max_tokens=16000)
    questions = _usable_questions(_extract_json(raw), n)
    _write_cache(cache_path, questions)
    return questions


def _summarize_with_policy(spec: dict, messages: list) -> list:
    """Compact ``messages`` with DeerFlowSummarizationMiddleware configured by ``spec``.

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
        return list(messages)

    sections = _render_durable_sections(redact_text(result.summary_text, getattr(get_app_config(), "pii_redaction", None)), [], [])
    return insert_after_leading_system_messages(
        list(result.preserved_messages),
        [HumanMessage(content=_render_data_block(sections, replace=True) if sections else "")],
    )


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
        answer = _call(ANSWER_PROMPT.format(context=context_text), qa["q"], run_name="answering qustions", max_tokens=400)
        verdict_raw = _call(JUDGE_PROMPT.format(question=qa["q"], gold=qa["gold"]), answer, run_name="judging answers", max_tokens=300)
        results.append({"q": qa["q"], "gold": qa["gold"], "answer": answer, **_parse_verdict(verdict_raw)})
    return results


def _recall_pct(scored: list) -> float:
    return round(100 * sum(scored) / (2 * len(scored)), 1) if scored else 0.0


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
    compressed = _summarize_with_policy(spec, copy.deepcopy(messages))
    elapsed = time.time() - t0

    context_text = serialize_for_exam(compressed, char_cap=900_000)
    results = answer_and_judge(context_text, questions)
    scored = [r["score"] for r in results]
    summary = {
        "policy": name,
        "spec": spec,
        "before_tokens": count_tokens_approximately(messages),
        "after_tokens": count_tokens_approximately(compressed),
        "after_msgs": len(compressed),
        "compress_seconds": round(elapsed, 1),
        "recall_pct": _recall_pct(scored),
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


def cache_keys(transcript_path: str | Path, cap_tokens: int, n_questions: int, evaluator: dict) -> tuple[str, str, dict]:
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
    return row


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
    ap.add_argument("--config", default=str(Path(__file__).with_name("config.json")), help="evaluation config: protocol, repetitions, evaluator sampling")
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

    # LangChain messages, capped with the middleware's default token counter.
    messages = load_transcript(args.transcript, cap_tokens=args.cap_tokens)
    qkey, rkey, key_inputs = cache_keys(args.transcript, args.cap_tokens, args.questions, config["evaluator"])
    questions = generate_questions(messages, args.questions, out_dir / f"questions-{qkey}.json")
    before_tokens = count_tokens_approximately(messages)
    print(f"loaded {len(messages)} messages ({before_tokens} tokens) from {args.transcript}; {len(questions)} questions")

    # Every arm runs ``repetitions`` times on the same questions; each repetition has its own cache file.
    summaries = []
    if args.also_uncompacted:
        s = _aggregate([run_uncompacted(messages, questions, out_dir / f"uncompacted-{rkey}-r{r}.json") for r in range(repetitions)])
        summaries.append(s)
        print(json.dumps(s, indent=1))

    for name in (n.strip() for n in args.policies.split(",")):
        if not name:
            continue
        if name not in POLICIES:
            print(f"unknown policy {name}, skipping")
            continue
        spec = POLICIES[name]
        # The policy spec changes what is kept and summarized, so it is part of the cache key.
        pkey = _fingerprint(rkey, name, spec)
        s = _aggregate([run_policy(name, spec, messages, questions, out_dir / f"policy-{name}-{pkey}-r{r}.json") for r in range(repetitions)])
        summaries.append(s)
        print(json.dumps(s, indent=1))

    # A bare message list, or a file without the label, counts as not synthetic.
    header = json.loads(Path(args.transcript).read_text(encoding="utf-8"))
    header = header if isinstance(header, dict) else {}
    source = {"synthetic": header.get("synthetic") is True, **{k: header[k] for k in _SOURCE_FIELDS if k in header}}

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"scorecard-{rkey}.json").write_text(json.dumps(summaries, indent=1), encoding="utf-8")
    # Provenance of this scorecard: no dataset text, no credentials or endpoints.
    metadata = {
        **key_inputs,
        "protocol": config["protocol"],
        "repetitions": repetitions,
        "transcript": Path(args.transcript).name,
        "transcript_source": source,
        "questions_key": qkey,
        "questions_written": len(questions),
        "results_key": rkey,
        "policies": {s["policy"]: s.get("spec", {}) for s in summaries},
        "prompt_sha256": {name: hashlib.sha256(p.encode("utf-8")).hexdigest() for name, p in (("question", QUESTION_PROMPT), ("answer", ANSWER_PROMPT), ("judge", JUDGE_PROMPT))},
    }
    (out_dir / f"run-{rkey}.json").write_text(json.dumps(metadata, indent=1), encoding="utf-8")

    # Side-by-side comparison of every policy, next to the scorecard JSON.
    if summaries:
        print()
        render_report(summaries, out_dir / f"scorecard-{rkey}.md")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted. Finished results stay in --out; rerun with --resume to continue.", file=sys.stderr)
        sys.exit(130)
