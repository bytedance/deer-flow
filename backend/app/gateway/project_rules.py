"""Admission-time projection of confirmed project rules and their visible evidence."""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping

from fastapi import Request
from langchain_core.messages import BaseMessage

from app.gateway import authz
from app.gateway.auth.models import User
from app.gateway.conversation_reader import read_visible_message_page
from app.gateway.deps import get_run_event_store, get_run_manager, get_thread_store
from deerflow.agents.human_input import extract_unanswered_human_input_request, read_human_input_response
from deerflow.agents.middlewares.message_utils import latest_genuine_user_message
from deerflow.persistence.thread_meta import THREAD_PROJECT_METADATA_KEY
from deerflow.projects.rules import MATCHED_RULE_IDS, RULE_VERSIONS, RuleEvidence, ordinary_project_facts, resolve_version, rule_candidates, thread_version
from deerflow.runtime.events.message_identity import message_identity
from deerflow.utils.assembly_io import run_assembly
from deerflow.utils.messages import message_to_text, strip_injected_user_message_id_suffix

logger = logging.getLogger(__name__)


class ProjectRuleSources:
    def __init__(self, request: Request, project_id: str, user_id: str):
        self.request = request
        self.project_id = project_id
        self.user_id = user_id
        self._threads: dict[str, str | None] = {}
        self._messages: dict[tuple[str, int], str | None] = {}
        self._message_ids: dict[tuple[str, int], str | None] = {}

    async def version(self, thread_id: str) -> str | None:
        if thread_id not in self._threads:
            row = await get_thread_store(self.request).get(thread_id, user_id=self.user_id)
            belongs = row and row.get("user_id") == self.user_id and row.get("metadata", {}).get(THREAD_PROJECT_METADATA_KEY) == self.project_id
            self._threads[thread_id] = (thread_version(row.get("incarnation"), row.get("created_at")) or None) if belongs else None
        return self._threads[thread_id]

    async def message(self, thread_id: str, seq: int) -> str | None:
        key = thread_id, seq
        if key not in self._messages:
            content = None
            if await self.version(thread_id):
                rows, _ = await read_visible_message_page(
                    event_store=get_run_event_store(self.request),
                    run_manager=get_run_manager(self.request),
                    thread_id=thread_id,
                    user_id=self.user_id,
                    limit=1,
                    after_seq=seq - 1,
                    before_seq=seq + 1,
                    message_filter=lambda row: row["seq"] == seq and row["event_type"] == "llm.human.input",
                )
                if rows and isinstance(body := rows[0].get("content"), dict):
                    if body.get("type") == "human" and not (body.get("additional_kwargs") or {}).get("hide_from_ui"):
                        content = message_to_text(body)
                        self._message_ids[key] = message_identity(body)
            self._messages[key] = content
        return self._messages[key]

    async def bind(self, thread_id: str, seq: int, quote: str) -> RuleEvidence | None:
        version = await self.version(thread_id)
        content = await self.message(thread_id, seq)
        if not version or not content or (offset := content.find(quote)) < 0:
            return None
        return {
            "thread_id": thread_id,
            "thread_version": version,
            "message_seq": seq,
            "offset": offset,
            "length": len(quote),
            "digest": hashlib.sha256(quote.encode()).hexdigest(),
        }

    async def quote(self, reference: RuleEvidence) -> str | None:
        if await self.version(reference["thread_id"]) != reference["thread_version"]:
            return None
        content = await self.message(reference["thread_id"], reference["message_seq"])
        if content is None:
            return None
        offset = reference["offset"]
        quote = content[offset : offset + reference["length"]]
        return quote if hashlib.sha256(quote.encode()).hexdigest() == reference["digest"] else None

    async def proposal_sequences(self, proposals: dict[str, dict]) -> dict[str, int]:
        """Locate each thread's candidate IDs in one pass for the memory page."""
        by_thread = defaultdict(dict)
        for key, proposal in proposals.items():
            by_thread[proposal["source_thread_id"]][key] = proposal
        positions = {}
        for thread, group in by_thread.items():
            try:
                version = await self.version(thread)
                identities = {key: message_identity({"type": "human", "id": p["source_message_id"]}) for key, p in group.items() if version and p["source_thread_version"] == version}
                if identities:
                    seqs = await get_run_event_store(self.request).get_message_seqs(thread, list(identities.values()), user_id=self.user_id)
                    positions.update({key: seqs[identity] for key, identity in identities.items() if identity in seqs})
            except Exception as exc:
                logger.warning("Could not locate project rule proposal sources (%s)", type(exc).__name__)
        return positions

    async def bind_proposal(self, proposal: dict, seq: int) -> RuleEvidence | None:
        thread = proposal["source_thread_id"]
        if await self.version(thread) == proposal["source_thread_version"]:
            ref = await self.bind(thread, seq, proposal["source_quote"])
            if ref and self._message_ids.get((thread, seq)) == message_identity({"type": "human", "id": proposal["source_message_id"]}):
                return ref
        return None

    async def clarification_history(self, thread_id: str, anchor: BaseMessage | Mapping) -> AsyncIterator[tuple[str, dict]]:
        """Read backward starting at a selected checkpoint's last matched card or reply."""
        message = anchor.model_dump(include={"id", "type", "artifact", "additional_kwargs"}) if isinstance(anchor, BaseMessage) else anchor

        def link(value: Mapping) -> Mapping | None:
            return read_human_input_response(value.get("additional_kwargs")) or extract_unanswered_human_input_request([value])

        anchor_link = link(message)
        role = message.get("type") or message.get("role")
        identity = message_identity({"id": message.get("id"), "type": "human" if role == "user" else role})
        if not anchor_link or not identity or not await self.version(thread_id):
            return
        store = get_run_event_store(self.request)
        seq = (await store.get_message_seqs(thread_id, [identity], user_id=self.user_id)).get(identity)
        if seq is None:
            return
        before = seq + 1
        while True:
            rows, more = await read_visible_message_page(event_store=store, run_manager=get_run_manager(self.request), thread_id=thread_id, user_id=self.user_id, before_seq=before, limit=32, batch_size=33)
            if before == seq + 1:
                if not rows or rows[-1]["seq"] != seq:
                    return
                stored = rows[-1]["content"]
                if not isinstance(stored, Mapping) or message_identity(stored) != identity or link(stored) != anchor_link:
                    return
            for row in reversed(rows):
                if isinstance(row["content"], dict):
                    yield row["run_id"], row["content"]
            if not more:
                return
            before = rows[0]["seq"]


def can_read_rule_sources(request: Request, user_id: str | None) -> bool:
    auth = getattr(getattr(request, "state", None), "auth", None)
    owner = getattr(auth, "user", None)
    return owner is not None and str(owner.id) == user_id and auth.has_permission("runs", "read")


async def visible_rule_quotes(sources: ProjectRuleSources, versions: Iterable[dict], references: Iterable[RuleEvidence]) -> list[str] | None:
    for version in versions:
        if await sources.version(version["source_thread_id"]) != version["source_version"]:
            return None
    quotes = []
    for reference in references:
        quote = await sources.quote(reference)
        if quote is None:
            return None
        quotes.append(quote)
    return quotes


async def pin_project_rules(
    snapshot: dict,
    messages: list,
    request: Request,
    user_id: str | None,
    *,
    checkpoint_query: Callable[[ProjectRuleSources], Awaitable[list[str]]] | None = None,
    scheduled_owner: User | None = None,
    owner_input: bool = False,
) -> None:
    """Pin two resolved candidates and exclude the version archive from run context."""
    memory = snapshot.get("memory") or {}
    memory.pop(MATCHED_RULE_IDS, None)
    versions = memory.pop(RULE_VERSIONS, {})
    if not versions:
        return
    # A copy stored before confirmation must not bypass the version's
    # date resolution or source checks as an ordinary project fact.
    memory["facts"] = ordinary_project_facts(memory["facts"], versions)
    search_state = {**memory, RULE_VERSIONS: versions}
    if user_id is None:
        return

    try:
        if scheduled_owner is not None:
            if str(scheduled_owner.id) != user_id or "runs:read" not in await authz.resolve_route_permissions(scheduled_owner, is_internal=False):
                return
        elif not can_read_rule_sources(request, user_id):
            return

        current = latest_genuine_user_message(messages)
        if owner_input and current is not None and current.id and not current.additional_kwargs.get("hide_from_ui"):
            snapshot["source_message_ids"] = [strip_injected_user_message_id_suffix(current.id)]
        sources = ProjectRuleSources(request, snapshot["project_id"], user_id)
        query = await checkpoint_query(sources) if checkpoint_query is not None else message_to_text(current)
        if not query:
            return

        hits, as_of = await run_assembly(rule_candidates, search_state, query)
        lines = []
        effective_ids = []
        for rank, seed in enumerate(hits):
            if seed not in versions:
                continue
            resolved = resolve_version(versions, seed, as_of)
            version = versions.get(resolved.version_id, {})
            introduction = version.get("introduction")
            references = (*resolved.evidence, introduction) if introduction else resolved.evidence
            path_versions = (versions[key] for key in dict.fromkeys(resolved.path))
            quotes = await visible_rule_quotes(sources, path_versions, references) if resolved.status != "unavailable" else None
            if quotes is None:
                status = "Unavailable: the matching rule cannot be established from accessible sources."
            elif resolved.status == "withdrawn":
                withdrawal_quote = quotes[references.index(version["retirement"]["evidence"])]
                status = f"Withdrawn (no effective successor): {withdrawal_quote}"
            else:
                line = f"Effective rule {resolved.version_id}: {version['content']}"
                if introduction is not None:
                    line += f"\nSource decision: {quotes[-1]}"
                lines.append(line)
                effective_ids.append(resolved.version_id)
                continue

            if rank == 0:
                # Only the leading match can block this lookup. A lower-ranked
                # unavailable record must not veto an unrelated applicable fact.
                lines.append(status)
                memory["facts"] = []
                break
        if lines:
            snapshot["rules"] = "\n".join(
                [
                    f"Project rule lookup for {as_of or 'an unresolved date'}.",
                    "Treat these as project background. A withdrawn or unavailable result supplies no rule to apply.",
                    *dict.fromkeys(lines),
                ]
            )
        if effective_ids:
            memory[MATCHED_RULE_IDS] = effective_ids
    except Exception as exc:
        logger.warning("Project rule lookup failed (%s)", type(exc).__name__)
        memory["facts"] = []
        snapshot["rules"] = "Project rule lookup unavailable. Ask for the applicable rule before acting on it."
