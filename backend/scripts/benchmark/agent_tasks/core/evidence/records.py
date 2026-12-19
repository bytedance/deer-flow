"""The records observers write, one JSON line each.

Every record carries the trial's identity (execution, task, arm, repetition)
and the call's identity: the Gateway run, the turn, the caller, the logical
model call and the attempt within it. A tool-call id is never an identity on
its own: a provider can number every response's calls from ``call_0``.

A record holds facts, never conclusions and never raw content. A message is
its role, its position, its length and the SHA-256 of its content; the
system text is digested in block order with generated ids removed, so two
requests whose system text differs only in a fresh id get the same digest.
Raw prompts and model output stay in the Gateway's own evidence.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contract import Caller, ObserverPlacement, parse_evidence_id

RECORD_VERSION = 1

# What a fresh id looks like in a system text: a UUID, or 16 or more hex digits.
# Removing them keeps a digest stable across trials and fails to remove
# nothing a test relies on; a system text whose meaning is an id is not a
# case this digest serves.
GENERATED_ID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b|\b[0-9a-fA-F]{16,}\b")
ID_PLACEHOLDER = "<id>"


class TrialIdentity(BaseModel):
    """The trial a record belongs to. ``run`` gives the observer this, never the record's own claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    execution_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    arm: str = Field(min_length=1)
    rep: int = Field(ge=1)


def caller_kind(caller: str) -> Caller | None:
    """Identify a concrete caller before checking its scope against the plan."""
    if caller == "lead":
        return "lead"
    if caller.startswith("subagent:") and caller.removeprefix("subagent:").strip():
        return "subagent"
    return None


class CallIdentity(BaseModel):
    """Which model call a record observed.

    ``logical_call`` counts the caller's decisions in the trial, from 1.
    ``attempt`` counts physical calls within one decision, from 1: a retry of
    the same decision has the same ``logical_call`` and the next ``attempt``.
    ``turn`` is the 1-based position of ``run_id`` among the trial's runs; a
    collector that does not know it yet leaves it ``None`` and fills it in when
    it closes.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str | None = None
    turn: int | None = Field(default=None, ge=1)
    caller: str = Field(min_length=1)
    logical_call: int = Field(ge=1)
    attempt: int = Field(ge=1)
    placement: ObserverPlacement

    @model_validator(mode="after")
    def _known_caller(self) -> CallIdentity:
        if caller_kind(self.caller) is None:
            raise ValueError(f"caller is lead or subagent:<name>; got {self.caller!r}")
        return self


class EventIdentity(BaseModel):
    """Which host event a record observed, for evidence that has no model call.

    The host names the task an event happened in. ``host_task_id`` is the
    host's own task id, never the benchmark's task slug; for the lead agent
    the host uses the run id. ``turn`` is the 1-based position of ``run_id``
    among the trial's runs and is filled in when the collector closes.
    Verification compares every field with the trial's runs and thread: a
    record is never attributed to a trial by its content hashes.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    turn: int | None = Field(default=None, ge=1)
    thread_id: str = Field(min_length=1)
    host_task_id: str = Field(min_length=1)
    caller: str = Field(min_length=1)

    @model_validator(mode="after")
    def _known_caller(self) -> EventIdentity:
        if caller_kind(self.caller) is None:
            raise ValueError(f"caller is lead or subagent:<name>; got {self.caller!r}")
        return self


class MessageFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    index: int = Field(ge=0)
    role: str
    chars: int = Field(ge=0)
    sha256: str
    # Present on an AI message with tool calls and on a tool result, so a reader
    # can pair them within one request. Never a key across requests.
    tool_call_ids: tuple[str, ...] = ()


class ModelRequestFacts(BaseModel):
    """``model_requests.v1``: one physical model request as MODEL_PHYSICAL saw it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    messages: tuple[MessageFact, ...]
    # Ordered digest of the system blocks with generated ids replaced.
    system_sha256: str | None
    system_blocks: int = Field(ge=0)
    tools_sha256: str
    tool_names: tuple[str, ...]
    # Named protocol markers and how often each occurs in the request, as the
    # observer was asked to count them. Never a boolean conclusion.
    markers: dict[str, int] = Field(default_factory=dict)
    # The request's split as the observer counted it with ``token_counter``:
    # ``system`` (outside and leading system messages), ``history``,
    # ``protected`` (from the last user message to the end) and ``total``.
    # ``None`` when the observer was given no counter; never a zero.
    tokens: dict[str, int] | None = None


class ContextBudgetFacts(BaseModel):
    """``context_budget.v1``: the budget a trimming step applied, as observed.

    ``source`` says where the numbers come from. A calibrated target and an
    observed boundary are different facts and are never merged.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["observed", "calibrated"]
    window_tokens: int | None = Field(default=None, ge=0)
    output_reserve_tokens: int | None = Field(default=None, ge=0)
    system_tokens: int | None = Field(default=None, ge=0)
    budget_tokens: int | None = Field(default=None, ge=0)
    protected_tokens: int | None = Field(default=None, ge=0)
    messages_before: int | None = Field(default=None, ge=0)
    messages_after: int | None = Field(default=None, ge=0)


SHA256_PATTERN = r"^[0-9a-f]{64}$"
Sha256 = Annotated[str, Field(pattern=SHA256_PATTERN)]


class CompactionFacts(BaseModel):
    """``context_compaction.v1``: one completed compaction as the host reported it.

    The fields of the extension API's ``CompactionEvent`` without its ids,
    which are the record's ``EventIdentity``. A hash is the host's
    ``canonical_hash`` of a message content or of the summary text, which is
    ``contract.canonical_sha256`` of the same value. No text is kept.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    transform_kind: str = Field(min_length=1)
    transform_version: str = Field(min_length=1)
    # In the order the messages left the conversation.
    source_content_hashes: tuple[Sha256, ...]
    output_content_hash: Sha256
    compacted_message_count: int = Field(ge=1)
    kept_message_count: int = Field(ge=0)

    @model_validator(mode="after")
    def _one_hash_per_message(self) -> CompactionFacts:
        if len(self.source_content_hashes) != self.compacted_message_count:
            raise ValueError("a compaction names one source hash for each compacted message")
        return self


_FACTS: dict[str, type[BaseModel]] = {"model_requests.v1": ModelRequestFacts, "context_budget.v1": ContextBudgetFacts, "context_compaction.v1": CompactionFacts}

# The identity a record of each evidence carries: a model call, or a host
# event. An id that is not listed observes model calls, as every id did
# before events existed.
IdentityKind = Literal["call", "event"]
_IDENTITY: dict[str, IdentityKind] = {"context_compaction.v1": "event"}


def identity_kind(evidence: str) -> IdentityKind:
    return _IDENTITY.get(evidence, "call")


class ObservationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record_version: Literal[1] = RECORD_VERSION
    evidence: str
    provider: str
    seq: int = Field(ge=1)
    trial: TrialIdentity
    # Exactly one identity, chosen by the evidence id. The other is left out
    # of the dump, so a record of model calls is written as it always was.
    call: CallIdentity | None = Field(default=None, exclude_if=lambda value: value is None)
    event: EventIdentity | None = Field(default=None, exclude_if=lambda value: value is None)
    facts: dict[str, Any]

    @model_validator(mode="after")
    def _facts_match(self) -> ObservationRecord:
        parse_evidence_id(self.evidence)
        kind = identity_kind(self.evidence)
        if kind == "call" and (self.call is None or self.event is not None):
            raise ValueError(f"a {self.evidence} record identifies a model call (call), never a host event")
        if kind == "event" and (self.event is None or self.call is not None):
            raise ValueError(f"a {self.evidence} record identifies a host event (event), never a model call")
        shape = _FACTS.get(self.evidence)
        if shape is not None:
            shape.model_validate(self.facts)
        return self


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _content_text(content: Any) -> str:
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)


def _blocks(content: Any) -> list[str]:
    """The text blocks of a message content in order. A string is one block."""
    if isinstance(content, str):
        return [content]
    if isinstance(content, Sequence):
        return [item.get("text", "") if isinstance(item, Mapping) else str(item) for item in content]
    return [_content_text(content)]


def system_digest(contents: Iterable[Any]) -> tuple[str | None, int]:
    """Ordered digest of every system block with generated ids replaced, and the block count."""
    blocks = [GENERATED_ID.sub(ID_PLACEHOLDER, block) for content in contents for block in _blocks(content)]
    if not blocks:
        return None, 0
    return sha256_text(json.dumps(blocks, ensure_ascii=False)), len(blocks)


def _role(message: Any) -> str:
    return str(getattr(message, "type", None) or (message.get("role") if isinstance(message, Mapping) else "unknown"))


def _content(message: Any) -> Any:
    return getattr(message, "content", None) if not isinstance(message, Mapping) else message.get("content")


def _call_ids(message: Any) -> tuple[str, ...]:
    calls = getattr(message, "tool_calls", None) or []
    ids = [str(call.get("id")) for call in calls if isinstance(call, Mapping) and call.get("id")]
    tool_call_id = getattr(message, "tool_call_id", None)
    if tool_call_id:
        ids.append(str(tool_call_id))
    return tuple(ids)


def _token_split(messages: Sequence[Any], system: list[Any], counter: Callable[[list[Any]], int]) -> dict[str, int]:
    head = 0
    while head < len(messages) and _role(messages[head]) == "system":
        head += 1
    tail = next((index for index in range(len(messages) - 1, head - 1, -1) if _role(messages[index]) in ("human", "user")), len(messages))
    parts = {"system": [*system, *messages[:head]], "history": list(messages[head:tail]), "protected": list(messages[tail:])}
    split = {name: counter(part) if part else 0 for name, part in parts.items()}
    return {**split, "total": counter([*system, *messages]) if (system or messages) else 0}


def model_request_facts(
    messages: Sequence[Any],
    *,
    system: Iterable[Any] = (),
    tools: Sequence[Any] = (),
    markers: Mapping[str, str] | None = None,
    system_messages: Sequence[Any] = (),
    token_counter: Callable[[list[Any]], int] | None = None,
) -> ModelRequestFacts:
    """Digest a model request into ``model_requests.v1`` facts. No content leaves this function.

    ``system`` is the system content a request carries outside ``messages``
    (LangChain's ``ModelRequest.system_message``); system messages inside
    ``messages`` count too, in order. ``markers`` maps a marker name to a
    literal substring whose occurrences are counted over the whole request.
    ``token_counter`` (for example LangChain's ``count_tokens_approximately``)
    adds the token split; it is applied to ``system_messages`` (the system
    message objects) and ``messages``, so it counts what a trimming guard counts.
    """
    system_contents = [*system, *(_content(message) for message in messages if _role(message) == "system")]
    digest, blocks = system_digest(system_contents)
    facts = []
    texts = [_content_text(content) for content in system_contents]
    for index, message in enumerate(messages):
        text = _content_text(_content(message))
        texts.append(text)
        facts.append(MessageFact(index=index, role=_role(message), chars=len(text), sha256=sha256_text(text), tool_call_ids=_call_ids(message)))
    names = []
    for tool in tools:
        name = tool.get("name") if isinstance(tool, Mapping) else getattr(tool, "name", None)
        if isinstance(tool, Mapping) and name is None and isinstance(tool.get("function"), Mapping):
            name = tool["function"].get("name")
        names.append(str(name))
    counted = {name: sum(text.count(literal) for text in texts) for name, literal in sorted((markers or {}).items())}
    tokens = _token_split(messages, list(system_messages), token_counter) if token_counter is not None else None
    return ModelRequestFacts(messages=tuple(facts), system_sha256=digest, system_blocks=blocks, tools_sha256=sha256_text(json.dumps(sorted(names))), tool_names=tuple(sorted(names)), markers=counted, tokens=tokens)
