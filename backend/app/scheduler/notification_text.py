"""Text of scheduled-task IM notices.

A notice reads on its own, in the owner's language, with one item per line:

1. the task title (``Scheduled task “{title}”``);
2. what happened, plus the last run's outcome where the main sentence would
   otherwise hide it;
3. ``Result: {summary}``, the same one-line run summary the tasks page shows,
   only when the agent replied (a run that succeeded or missed its goal);
4. where to look: ``Open DeerFlow → Scheduled tasks for details.``

It carries no task, run or thread IDs, no URLs (most deployments run on
localhost or a LAN, so a link would be dead on the phone that receives it), no
timestamps and no internal codes. Agent-written text (the stop condition, the
reply) passes through :func:`redact_egress_text` before it leaves for a
third-party platform.

Payload (``payload_version`` 2, written by the scheduler's finalization
observer): ``task_title``, ``locale`` (``None`` = the configured default),
``reason_code``, ``latest_reason_code``, ``run_status``, optional
``relied_on_assumption`` (present only when a goal was met), ``stop_condition``
(``task_stopped``) and ``max_runs`` (``task_finished``). Rows written before
version 2 render with the same templates.
"""

from __future__ import annotations

import re
from typing import Any, get_args

from deerflow.config.channel_connections_config import NotificationLocale
from deerflow.persistence.scheduled_task_runs.sql import run_summary

# One source of truth: the config type that ``/preferences`` also accepts.
NOTIFICATION_LOCALES: tuple[str, ...] = get_args(NotificationLocale)
DEFAULT_NOTIFICATION_LOCALE = "en-US"

_CONDITION_LIMIT = 200
_TITLE_LIMIT = 200

_EGRESS_REDACTION = "[redacted]"
# Whole blocks go before the line rules: a header rule would otherwise consume
# the opening delimiter, leaving the block pattern without a start marker and
# the key body behind it in plain text.
_EGRESS_BLOCK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
)
# Best-effort scrub before run content leaves for a third-party IM platform.
# Patterns mirror the high-confidence secret detectors in skillscan.
_EGRESS_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
)
# A quoted key or a separator-prefixed name (`access_token`, `client_secret`,
# `MY_API_KEY`) still binds a credential. The leading guard is not `\b` so the
# separator before the credential word is allowed, while `tokenizer` and
# `secretive` stay quiet. Matching starts at the credential word, leaving any
# prefix such as `ACCESS_` in place; quoted keys and values keep their quotes.
# A value on the next indented line is matched only when that line contains
# just the value, so an empty binding cannot swallow a following assignment.
_CREDENTIAL_KEY_PATTERN = r"(?:token|password|passwd|api[_-]?key|secret|credential|signature)s?"
_NEXT_CREDENTIAL_BINDING = rf"(?![ \t]*[\"']?[A-Za-z0-9_.-]*{_CREDENTIAL_KEY_PATTERN}[\"']?[ \t]*[:=])"
_EGRESS_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    rf"""
    (?<![A-Za-z0-9])
    (?P<key>{_CREDENTIAL_KEY_PATTERN})
    (?P<between>["']?[ \t]*[:=][ \t]*)
    (?:
        "(?P<double>(?:\\.|[^"\\\r\n])*)"?
        |
        '(?P<single>(?:\\.|[^'\\\r\n])*)'?
        |
        (?P<block_newline>\r?\n[ \t]+)(?:
            "(?P<block_double>(?:\\.|[^"\\\r\n])*)"
            |
            '(?P<block_single>(?:\\.|[^'\\\r\n])*)'
            |
            (?P<block_bare>[^\s"']+)
        )(?P<block_tail>[ \t]*(?:[#][^\r\n]*)?)(?=\r?$)
        |
        (?P<bare>[^\s"',;}}\]]+(?:[,;]{_NEXT_CREDENTIAL_BINDING}[^\s"',;}}\]]+)*)
    )
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)
_TOKEN_USAGE_KEYS = frozenset(
    {
        "tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "reasoning_tokens",
    }
)
# The patterns above only reach a value that follows a secret-like key. Two
# credential carriers have no such key: a URL's user info
# (``postgres://user:pass@host``) and an ``Authorization``/``Cookie`` header
# value (``Authorization: Bearer ...``). Both are common in agent replies about
# deployments and API calls, and both would otherwise reach the IM platform
# verbatim. Only the credential itself is replaced, so the scheme and the rest
# of the line keep reading normally.
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][\w+.-]*://)([^/?#\s@]+)@")
# The value may be quoted with the scheme outside the quotes, so both
# ``Authorization: Bearer x`` and ``Authorization: "Bearer x"`` are covered.
_AUTH_HEADER_RE = re.compile(r"(?i)(\bauthorization\b\s*[:=]\s*)(?:[\"']?(?:(bearer|basic|token|digest)\s+)?[\"']?)([^\s\"';]+)[\"']?")
# ``Digest`` carries the credential as a list of ``name=value`` fields
# (``username="…", nonce="…", response="…"``). Only the first field follows the
# scheme, so the token rule would leave the rest visible; the whole header value
# goes instead, the same way the cookie rule handles its pair list.
_DIGEST_HEADER_RE = re.compile(r"(?i)(\bauthorization\b\s*[:=]\s*)(?:[\"']?digest\s+)([^\n]+)")
# A cookie header carries one ``name=value`` pair per ``;``-separated segment,
# and only the first pair follows the header name, so the whole value goes.
_COOKIE_HEADER_RE = re.compile(r"(?i)(\bcookie\b\s*[:=]\s*)([^\n]+)")


def _redact_url_userinfo(match: re.Match[str]) -> str:
    return f"{match.group(1)}{_EGRESS_REDACTION}@"


def _redact_auth_header(match: re.Match[str]) -> str:
    scheme = match.group(2)
    prefix = f"{match.group(1)}{scheme} " if scheme else match.group(1)
    return f"{prefix}{_EGRESS_REDACTION}"


def _redact_digest_header(match: re.Match[str]) -> str:
    return f"{match.group(1)}Digest {_EGRESS_REDACTION}"


def _redact_cookie_header(match: re.Match[str]) -> str:
    return f"{match.group(1)}{_EGRESS_REDACTION}"


def _redact_credential_assignment(match: re.Match[str]) -> str:
    if _is_token_usage_measurement(match):
        return match.group(0)
    prefix = match.group("key") + match.group("between")
    if match.group("block_newline") is not None:
        if match.group("block_double") is not None:
            value = f'"{_EGRESS_REDACTION}"'
        elif match.group("block_single") is not None:
            value = f"'{_EGRESS_REDACTION}'"
        else:
            value = _EGRESS_REDACTION
        return f"{prefix}{match.group('block_newline')}{value}{match.group('block_tail')}"
    if match.group("double") is not None:
        return f'{prefix}"{_EGRESS_REDACTION}"'
    if match.group("single") is not None:
        return f"{prefix}'{_EGRESS_REDACTION}'"
    return f"{prefix}{_EGRESS_REDACTION}"


def _is_token_usage_measurement(match: re.Match[str]) -> bool:
    text = match.string
    start = match.start("key")
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] in "_.-"):
        start -= 1
    name = text[start : match.end("key")].lower()
    if name not in _TOKEN_USAGE_KEYS:
        return False
    if match.group("double") is not None or match.group("single") is not None:
        return False
    return re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[.,;:!?)]*", match.group("bare") or "") is not None


def redact_egress_text(text: str) -> str:
    """Scrub likely secrets from text before it is pushed to external IM."""
    if not text:
        return text
    redacted = text
    for pattern in _EGRESS_BLOCK_PATTERNS:
        redacted = pattern.sub(_EGRESS_REDACTION, redacted)
    redacted = _URL_USERINFO_RE.sub(_redact_url_userinfo, redacted)
    redacted = _DIGEST_HEADER_RE.sub(_redact_digest_header, redacted)
    redacted = _AUTH_HEADER_RE.sub(_redact_auth_header, redacted)
    redacted = _COOKIE_HEADER_RE.sub(_redact_cookie_header, redacted)
    redacted = _EGRESS_CREDENTIAL_ASSIGNMENT_RE.sub(_redact_credential_assignment, redacted)
    for pattern in _EGRESS_SECRET_PATTERNS:
        redacted = pattern.sub(_EGRESS_REDACTION, redacted)
    return redacted


# Readable text for host-defined goal reason codes (``blocked:`` prefix
# removed), per locale. Keys mirror the goal blockers and stand-down reasons;
# model or provider error text is never forwarded.
_GOAL_REASON_TEXT: dict[str, dict[str, str]] = {
    "en-US": {
        "missing_evidence": "the goal check found evidence missing",
        "needs_user_input": "it needs your input",
        "run_failed": "the goal check found the work unfinished",
        "external_wait": "it is waiting on something external",
        "goal_not_met_yet": "the goal is not met yet",
        "no_verdict": "no goal verdict was recorded",
        "consecutive_unmet": "3 scheduled runs in a row did not meet the goal",
        "evaluator_failed": "the goal check could not run",
        "max_continuations_reached": "the continuation limit was reached",
        "no_progress_detected": "no progress was made between turns",
        "token_capped": "the token budget was reached",
        "loop_capped": "repeated tool calls reached the safety limit",
        "recursion_capped": "the run reached its step limit",
        "no_durable_end_of_turn": "no final reply was saved",
        "thread_changed_after_evaluation": "the conversation changed during the goal check",
        "thread_changed_before_continuation": "the conversation changed during the goal check",
        "unknown": "no reason was recorded",
    },
    "zh-CN": {
        "missing_evidence": "目标检查发现缺少依据",
        "needs_user_input": "需要你提供信息",
        "run_failed": "目标检查发现工作未完成",
        "external_wait": "正在等待外部条件",
        "goal_not_met_yet": "目标尚未达成",
        "no_verdict": "没有记录目标检查结果",
        "consecutive_unmet": "连续 3 次定时运行未达成目标",
        "evaluator_failed": "目标检查未能运行",
        "max_continuations_reached": "已达到继续处理的次数上限",
        "no_progress_detected": "多轮之间没有进展",
        "token_capped": "已达到 token 预算",
        "loop_capped": "重复工具调用触发了安全停止",
        "recursion_capped": "运行达到了步数上限",
        "no_durable_end_of_turn": "没有保存最终回复",
        "thread_changed_after_evaluation": "目标检查期间对话发生了变化",
        "thread_changed_before_continuation": "目标检查期间对话发生了变化",
        "unknown": "没有记录原因",
    },
}

_TEXT: dict[str, dict[str, str]] = {
    "en-US": {
        "title": "Scheduled task “{title}”",
        "untitled": "Untitled task",
        "run_completed": "Finished a run.",
        "goal_met": "Goal met.",
        "goal_met_with_assumption": "Goal met, with an assumption.",
        "run_failed": "A run failed.",
        "run_unmet": "Ran, but the goal wasn't met: {reason}.",
        "run_unmet_bare": "Ran, but the goal wasn't met.",
        "task_paused": "Paused after 3 runs in a row missed the goal: {reason}.",
        "task_paused_bare": "Paused after 3 runs in a row missed the goal.",
        "task_stopped_condition": "Paused by agent: its stop condition was met ({condition}).",
        "task_stopped": "Paused by agent: its stop condition was met.",
        "finished_max_runs": "Finished: all {max_runs} automatic runs are done.",
        "finished_one_run": "Finished: its one automatic run is done.",
        "finished_all_runs": "Finished: all automatic runs are done.",
        "finished_end_at": "Finished: its end time has been reached.",
        "finished": "Finished.",
        "update": "There is an update.",
        "last_failed": "The last run failed.",
        "last_unmet": "The last run didn't meet the goal: {reason}.",
        "last_unmet_bare": "The last run didn't meet the goal.",
        "last_interrupted": "The last run was interrupted.",
        "runtime_title": "Task “{title}”",
        "runtime_untitled": "Untitled conversation",
        "runtime_completed": "Completed.",
        "runtime_failed": "Failed to complete.",
        "human_input_requested": "Waiting for your input in the conversation.",
        "question": "Question: {question}",
        "result": "Result: {summary}",
        "closing": "Open DeerFlow → Scheduled tasks for details.",
        "runtime_closing": "Open DeerFlow → Conversations for details.",
        "human_input_closing": "Open DeerFlow → Conversations to continue.",
        "sentence_gap": " ",
    },
    "zh-CN": {
        "title": "定时任务“{title}”",
        "untitled": "未命名任务",
        "run_completed": "完成了一次运行。",
        "goal_met": "目标已达成。",
        "goal_met_with_assumption": "目标已达成（含假设）。",
        "run_failed": "一次运行出错了。",
        "run_unmet": "已运行，但目标未达成：{reason}。",
        "run_unmet_bare": "已运行，但目标未达成。",
        "task_paused": "连续 3 次未达成目标，已自动暂停。最近一次的原因：{reason}。",
        "task_paused_bare": "连续 3 次未达成目标，已自动暂停。",
        "task_stopped_condition": "已由智能体暂停：停止条件已满足（{condition}）。",
        "task_stopped": "已由智能体暂停：停止条件已满足。",
        "finished_max_runs": "已结束：{max_runs} 次自动运行已全部完成。",
        "finished_one_run": "已结束：唯一一次自动运行已完成。",
        "finished_all_runs": "已结束：自动运行已全部完成。",
        "finished_end_at": "已结束：已到结束时间。",
        "finished": "已结束。",
        "update": "有新的动态。",
        "last_failed": "最后一次运行出错了。",
        "last_unmet": "最后一次运行未达成目标：{reason}。",
        "last_unmet_bare": "最后一次运行未达成目标。",
        "last_interrupted": "最后一次运行被中断了。",
        "runtime_title": "任务“{title}”",
        "runtime_untitled": "未命名对话",
        "runtime_completed": "已完成。",
        "runtime_failed": "运行失败，未能完成。",
        "human_input_requested": "正在等待你在对话中确认或补充信息。",
        "question": "待确认：{question}",
        "result": "结果：{summary}",
        "closing": "在 DeerFlow 的定时任务页查看详情。",
        "runtime_closing": "在 DeerFlow 的对话页查看详情。",
        "human_input_closing": "在 DeerFlow 的对话页继续处理。",
        "sentence_gap": "",
    },
}

# Events whose notice may carry the run's one-line result, and the run
# outcomes that have one (the agent replied; a failed or interrupted run's
# partial reply is not a result).
_SUMMARY_EVENTS = frozenset({"run_completed", "run_unmet", "task_paused", "task_stopped", "task_finished"})
_SUMMARY_RUN_STATUSES = frozenset({"success", "unmet"})
# Rows written before payload version 2 carry no ``run_status`` for these.
_LEGACY_RUN_STATUS = {"run_completed": "success", "run_failed": "failed", "run_unmet": "unmet", "task_paused": "unmet"}
_RUNTIME_SOURCE_KINDS = frozenset({"run", "human_input_request"})


def _payload(delivery: dict[str, Any]) -> dict[str, Any]:
    payload = delivery.get("payload")
    return payload if isinstance(payload, dict) else {}


def _is_runtime_delivery(delivery: dict[str, Any]) -> bool:
    payload = _payload(delivery)
    source_kind = delivery.get("source_kind") or payload.get("source_kind")
    if isinstance(source_kind, str) and source_kind in _RUNTIME_SOURCE_KINDS:
        return True
    if delivery.get("event") == "human_input_requested":
        return True
    return not delivery.get("task_id") and not delivery.get("task_run_id") and bool(delivery.get("run_id"))


def _run_status(delivery: dict[str, Any]) -> str | None:
    status = _payload(delivery).get("run_status")
    if isinstance(status, str) and status:
        return status
    return _LEGACY_RUN_STATUS.get(delivery.get("event") or "")


def wants_result_summary(delivery: dict[str, Any]) -> bool:
    """Whether the notice carries a result line, so the worker resolves the run's reply."""
    return bool(delivery.get("run_id")) and delivery.get("event") in _SUMMARY_EVENTS and _run_status(delivery) in _SUMMARY_RUN_STATUSES


def resolve_locale(delivery: dict[str, Any], default_locale: str = DEFAULT_NOTIFICATION_LOCALE) -> str:
    """The row's locale (the owner's UI language), else the configured default."""
    locale = _payload(delivery).get("locale")
    if isinstance(locale, str) and locale in NOTIFICATION_LOCALES:
        return locale
    return default_locale if default_locale in NOTIFICATION_LOCALES else DEFAULT_NOTIFICATION_LOCALE


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _truncate(text: str, *, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# Codes that only restate "the goal wasn't met" (or say nothing): the notice
# uses its reason-less sentence instead of "…wasn't met: the goal is not met yet."
_NO_EXTRA_REASON = frozenset({"goal_not_met_yet", "unknown"})


def goal_reason_text(code: object, locale: str) -> str | None:
    """Readable text of a host goal reason code (``blocked:`` prefix optional), else None.

    ``locale`` is one of ``NOTIFICATION_LOCALES``. Only host-defined codes have
    text, so evaluator or provider wording never passes through. The IM
    ``/goal`` reply (``app/channels/goal_status.py``) shares these texts.
    """
    if not isinstance(code, str):
        return None
    return _GOAL_REASON_TEXT[locale].get(code.removeprefix("blocked:"))


def _reason_text(code: object, locale: str) -> str | None:
    """Readable reason for a goal code, or None when it would add nothing."""
    if isinstance(code, str) and code.removeprefix("blocked:") in _NO_EXTRA_REASON:
        return None
    return goal_reason_text(code, locale)


def _with_reason(key: str, code: object, locale: str) -> str:
    """The ``key`` sentence with the reason, or its ``{key}_bare`` form without one."""
    reason = _reason_text(code, locale)
    text = _TEXT[locale]
    return text[f"{key}_bare"] if reason is None else text[key].format(reason=reason)


def _title(payload: dict[str, Any], locale: str, *, runtime: bool = False) -> str:
    raw_title = payload.get("task_title") or payload.get("thread_title")
    title = _one_line(redact_egress_text(raw_title)) if isinstance(raw_title, str) else ""
    fallback_key = "runtime_untitled" if runtime else "untitled"
    return _truncate(title, limit=_TITLE_LIMIT) if title else _TEXT[locale][fallback_key]


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _last_run_suffix(event: str, run_status: str | None, payload: dict[str, Any], locale: str) -> str | None:
    """The last run's outcome, appended where the main sentence would hide it."""
    text = _TEXT[locale]
    if run_status == "failed":
        return text["last_failed"]
    if run_status == "unmet":
        return _with_reason("last_unmet", payload.get("latest_reason_code"), locale)
    if run_status == "interrupted" and event == "task_stopped":
        return text["last_interrupted"]
    return None


def _what_happened(delivery: dict[str, Any], locale: str, *, runtime: bool = False) -> str:
    text = _TEXT[locale]
    payload = _payload(delivery)
    event = delivery.get("event") or ""
    run_status = _run_status(delivery)
    parts: list[str]
    if event == "human_input_requested":
        parts = [text["human_input_requested"]]
    elif event == "run_completed":
        parts = [text["runtime_completed" if runtime else "run_completed"]]
        if "relied_on_assumption" in payload:
            parts.append(text["goal_met_with_assumption"] if payload.get("relied_on_assumption") is True else text["goal_met"])
    elif event == "run_failed":
        # Raw error text never leaves: tracebacks can carry hosts, paths and tokens.
        parts = [text["runtime_failed" if runtime else "run_failed"]]
    elif event == "run_unmet":
        parts = [_with_reason("run_unmet", payload.get("reason_code"), locale)]
    elif event == "task_paused":
        # The pause reason itself is fixed (3 misses); show the latest miss's reason.
        latest = payload.get("latest_reason_code")
        if latest is None and payload.get("reason_code") != "consecutive_unmet":
            latest = payload.get("reason_code")
        parts = [_with_reason("task_paused", latest, locale)]
    elif event == "task_stopped":
        condition = payload.get("stop_condition")
        condition = _truncate(_one_line(redact_egress_text(condition)), limit=_CONDITION_LIMIT) if isinstance(condition, str) else ""
        parts = [text["task_stopped_condition"].format(condition=condition) if condition else text["task_stopped"]]
        if (suffix := _last_run_suffix(event, run_status, payload, locale)) is not None:
            parts.append(suffix)
    elif event == "task_finished":
        reason = payload.get("reason_code")
        if reason == "end_at":
            parts = [text["finished_end_at"]]
        elif reason == "max_runs":
            max_runs = _positive_int(payload.get("max_runs"))
            parts = [text["finished_one_run"] if max_runs == 1 else text["finished_max_runs"].format(max_runs=max_runs) if max_runs is not None else text["finished_all_runs"]]
        else:
            parts = [text["finished"]]
        if (suffix := _last_run_suffix(event, run_status, payload, locale)) is not None:
            parts.append(suffix)
    else:
        parts = [text["update"]]
    return text["sentence_gap"].join(parts)


def render_notification_text(delivery: dict[str, Any], *, default_locale: str = DEFAULT_NOTIFICATION_LOCALE) -> str:
    """Render one self-contained notice: title, what happened, result, where to look.

    ``payload["result_summary"]`` is the run's final reply, attached by the
    delivery worker at send time; it is redacted as a whole (so a multi-line
    secret is gone before a line is taken) and reduced to the tasks page's
    one-line run summary.
    """
    locale = resolve_locale(delivery, default_locale)
    text = _TEXT[locale]
    payload = _payload(delivery)
    runtime = _is_runtime_delivery(delivery)
    event = delivery.get("event") or ""
    title_template = text["runtime_title" if runtime else "title"]
    lines = [title_template.format(title=_title(payload, locale, runtime=runtime)), _what_happened(delivery, locale, runtime=runtime)]
    if event == "human_input_requested":
        raw_question = payload.get("question") or payload.get("result_summary")
        if isinstance(raw_question, str):
            question = _truncate(_one_line(redact_egress_text(raw_question)), limit=_CONDITION_LIMIT)
            if question:
                lines.append(text["question"].format(question=question))
    else:
        reply = payload.get("result_summary")
        if wants_result_summary(delivery) and isinstance(reply, str):
            summary = run_summary(redact_egress_text(reply))
            if summary:
                lines.append(text["result"].format(summary=summary))
    closing_key = "human_input_closing" if event == "human_input_requested" else ("runtime_closing" if runtime else "closing")
    lines.append(text[closing_key])
    return "\n".join(lines)
