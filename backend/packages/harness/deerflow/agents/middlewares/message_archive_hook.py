"""Persists summarized-away messages to ``{thread_dir}/message_archive.jsonl``."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from langchain_core.messages import AnyMessage, HumanMessage
from langgraph.runtime import Runtime

from deerflow.config.paths import get_paths
from deerflow.runtime.context_keys import CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY
from deerflow.runtime.serialization import serialize_lc_object
from deerflow.runtime.user_context import resolve_runtime_user_id

if TYPE_CHECKING:
    from deerflow.agents.middlewares.summarization_middleware import BeforeSummarizationHook, SummarizationEvent

logger = logging.getLogger(__name__)


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def resolve_verified_message_run_ids(
    messages: Sequence[AnyMessage],
    runtime: Runtime | None,
) -> dict[str, str]:
    """Resolve server-verified ``message_id -> run_id`` provenance for the active run.

    Only server-owned runtime signals are trusted: ``runtime.context["run_id"]``,
    ``CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY`` (set by the run worker), and
    ``runtime.context["__run_journal"]``. Messages that predate the current run
    boundary are intentionally left unattributed so earlier turns are never
    mis-tagged with a later run's ID.
    """
    context = getattr(runtime, "context", None) if runtime is not None else None
    if not isinstance(context, Mapping):
        return {}

    journal = context.get("__run_journal")
    current_run_id = _non_empty_str(context.get("run_id"))
    if current_run_id is None:
        current_run_id = _non_empty_str(getattr(journal, "run_id", None))
    if current_run_id is None:
        return {}

    raw_pre_existing = context.get(CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY)
    has_pre_existing_boundary = CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY in context and isinstance(raw_pre_existing, (set, frozenset, list, tuple))
    pre_existing_ids: frozenset[str] = frozenset(item for item in raw_pre_existing if isinstance(item, str) and item) if has_pre_existing_boundary else frozenset()

    current_ids: set[str] = set()
    if has_pre_existing_boundary:
        if pre_existing_ids:
            last_pre_idx = -1
            for idx, msg in enumerate(messages):
                msg_id = _non_empty_str(getattr(msg, "id", None))
                if msg_id is not None and msg_id in pre_existing_ids:
                    last_pre_idx = idx
            tail = messages[last_pre_idx + 1 :]
        else:
            tail = messages
        for msg in tail:
            msg_id = _non_empty_str(getattr(msg, "id", None))
            if msg_id is not None:
                current_ids.add(msg_id)
    else:
        opening_idx: int | None = None
        for idx, msg in enumerate(messages):
            if not isinstance(msg, HumanMessage):
                continue
            additional_kwargs = getattr(msg, "additional_kwargs", None)
            msg_run_id = additional_kwargs.get("run_id") if isinstance(additional_kwargs, Mapping) else None
            if msg_run_id == current_run_id:
                opening_idx = idx
                break
        if opening_idx is None:
            for idx in range(len(messages) - 1, -1, -1):
                msg = messages[idx]
                if not isinstance(msg, HumanMessage):
                    continue
                additional_kwargs = getattr(msg, "additional_kwargs", None)
                msg_run_id = additional_kwargs.get("run_id") if isinstance(additional_kwargs, Mapping) else None
                if msg_run_id is None:
                    opening_idx = idx
                break
        if opening_idx is not None:
            for msg in messages[opening_idx:]:
                msg_id = _non_empty_str(getattr(msg, "id", None))
                if msg_id is not None:
                    current_ids.add(msg_id)

    if journal is not None and _non_empty_str(getattr(journal, "run_id", None)) == current_run_id:
        persisted_identities: set[str] = set()
        for attr in ("_persisted_ai_message_identities", "_persisted_tool_message_identities"):
            raw_identities = getattr(journal, attr, None)
            if isinstance(raw_identities, (set, frozenset)):
                persisted_identities.update(item for item in raw_identities if isinstance(item, str) and item)
        for msg in messages:
            msg_id = _non_empty_str(getattr(msg, "id", None))
            if msg_id is not None and (msg_id in persisted_identities or f"message:{msg_id}" in persisted_identities):
                current_ids.add(msg_id)

    return {msg_id: current_run_id for msg_id in current_ids}


class MessageArchiveHook:
    """Writes ``messages_to_summarize`` to a per-thread JSONL archive, deduped by ``(id, run_id)``."""

    def __call__(self, event: SummarizationEvent) -> None:
        if not event.thread_id or not event.messages_to_summarize:
            return
        try:
            user_id = resolve_runtime_user_id(event.runtime)
            verified_run_ids = dict(event.message_run_ids) if event.message_run_ids else resolve_verified_message_run_ids(event.messages_to_summarize, event.runtime)
            self._write(
                event.thread_id,
                list(event.messages_to_summarize),
                user_id=user_id,
                message_run_ids=verified_run_ids,
            )
        except Exception:
            logger.exception("MessageArchiveHook: failed to write message archive for thread %s", event.thread_id)

    def _write(
        self,
        thread_id: str,
        messages: list[AnyMessage],
        *,
        user_id: str,
        message_run_ids: Mapping[str, str] | None = None,
    ) -> None:
        archive_path = get_paths().thread_dir(thread_id, user_id=user_id) / "message_archive.jsonl"
        archive_path.parent.mkdir(parents=True, exist_ok=True)

        existing_keys: set[tuple[str, str | None]] = set()
        if archive_path.exists():
            try:
                with archive_path.open("r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                        except json.JSONDecodeError:
                            logger.debug("MessageArchiveHook: skipping corrupt line in %s", archive_path)
                            continue
                        if isinstance(data, dict):
                            msg_id = _non_empty_str(data.get("id"))
                            if msg_id is not None:
                                existing_keys.add((msg_id, _non_empty_str(data.get("run_id"))))
            except OSError:
                logger.debug("MessageArchiveHook: could not read existing archive at %s", archive_path)

        run_id_map = message_run_ids or {}
        new_lines: list[str] = []
        for msg in messages:
            msg_dict = serialize_lc_object(msg)
            if not isinstance(msg_dict, dict):
                continue
            # Top-level run_id on archive entries is strictly server-verified provenance.
            msg_dict.pop("run_id", None)
            msg_id = _non_empty_str(msg_dict.get("id"))
            verified_run_id = _non_empty_str(run_id_map.get(msg_id)) if msg_id is not None else None
            if verified_run_id is not None:
                msg_dict["run_id"] = verified_run_id
            if msg_id is not None:
                dedupe_key = (msg_id, verified_run_id)
                if dedupe_key in existing_keys:
                    continue
                existing_keys.add(dedupe_key)
            new_lines.append(json.dumps(msg_dict, ensure_ascii=False, allow_nan=False))

        if not new_lines:
            return

        with archive_path.open("a", encoding="utf-8") as f:
            f.write("\n".join(new_lines) + "\n")


message_archive_hook: BeforeSummarizationHook = MessageArchiveHook()
