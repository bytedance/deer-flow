"""Provider-independent message snapshots.

The envelopes are frozen. Open-ended payloads (including tool artifacts) retain
their Python types and are deep-copied on construction and on export. This keeps
a provider's working copy independent of conversation history.
"""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, fields
from typing import Any, Literal

type Metadata = Mapping[str, Any]


def _copy_value(value: Any) -> Any:
    if isinstance(value, (str, bytes, int, float, bool, type(None), frozenset)):
        return value
    if isinstance(value, Mapping):
        return {key: _copy_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_copy_value(item) for item in value)
    if isinstance(value, _Snapshot):
        return type(value)(**{item.name: getattr(value, item.name) for item in fields(value)})
    return deepcopy(value)


@dataclass(frozen=True, slots=True)
class _Snapshot:
    def __post_init__(self) -> None:
        for item in fields(self):
            object.__setattr__(self, item.name, _copy_value(getattr(self, item.name)))


@dataclass(frozen=True, slots=True, kw_only=True)
class _Record(_Snapshot):
    """Unknown keys stay at their original level, including a literal 'extras' key."""

    extras: Metadata = field(default_factory=dict)
    # Fields absent on the wire, including typed views of nested media sources.
    _omitted: frozenset[str] = field(default=frozenset(), repr=False)


@dataclass(frozen=True, slots=True)
class ToolCall(_Record):
    id: str | None
    name: str
    args: Metadata
    type: str = "tool_call"


@dataclass(frozen=True, slots=True)
class InvalidToolCall(_Record):
    id: str | None
    name: str | None
    args: str | None
    error: str | None
    type: str = "invalid_tool_call"


@dataclass(frozen=True, slots=True)
class UsageMetadata(_Record):
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    input_token_details: Metadata | None = None
    output_token_details: Metadata | None = None


@dataclass(frozen=True, slots=True)
class TextBlock(_Record):
    text: str
    type: str = "text"


@dataclass(frozen=True, slots=True)
class _MediaBlock(_Record):
    url: str | None = None
    base64: str | None = None
    mime_type: str | None = None


@dataclass(frozen=True, slots=True)
class ImageBlock(_MediaBlock):
    type: str = "image"


@dataclass(frozen=True, slots=True)
class FileBlock(_MediaBlock):
    filename: str | None = None
    type: str = "file"


@dataclass(frozen=True, slots=True)
class AudioBlock(_MediaBlock):
    type: str = "audio"


@dataclass(frozen=True, slots=True)
class ThinkingBlock(_Record):
    thinking: str
    signature: str | None = None
    type: str = "thinking"


@dataclass(frozen=True, slots=True)
class RedactedThinkingBlock(_Record):
    data: str
    type: str = "redacted_thinking"


@dataclass(frozen=True, slots=True)
class ReasoningBlock(_Record):
    reasoning: str | None = None
    summary: list[Any] | None = None
    encrypted_content: str | None = None
    id: str | None = None
    type: str = "reasoning"


@dataclass(frozen=True, slots=True)
class RefusalBlock(_Record):
    refusal: str
    type: str = "refusal"


@dataclass(frozen=True, slots=True)
class RawContentBlock(_Snapshot):
    data: Metadata


# A bare string inside a list is distinct from both a text block and scalar content.
type ContentBlock = str | TextBlock | ImageBlock | FileBlock | AudioBlock | ThinkingBlock | RedactedThinkingBlock | ReasoningBlock | RefusalBlock | RawContentBlock
type Content = str | tuple[ContentBlock, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Message(_Snapshot):
    content: Content = ""
    id: str | None = None
    name: str | None = None
    additional_kwargs: Metadata = field(default_factory=dict)
    response_metadata: Metadata = field(default_factory=dict)
    extras: Metadata = field(default_factory=dict)
    is_chunk: bool = False


@dataclass(frozen=True, slots=True)
class SystemMessage(_Message):
    """System or developer instructions."""


@dataclass(frozen=True, slots=True)
class HumanMessage(_Message):
    """User input, including structured replies to clarification requests."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AssistantMessage(_Message):
    tool_calls: tuple[ToolCall, ...] = ()
    invalid_tool_calls: tuple[InvalidToolCall, ...] = ()
    usage_metadata: UsageMetadata | None = None
    tool_call_chunks: tuple[Metadata, ...] = ()
    chunk_position: Literal["last"] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolMessage(_Message):
    tool_call_id: str
    status: Literal["success", "error"] = "success"
    artifact: Any = None


@dataclass(frozen=True, slots=True, kw_only=True)
class FunctionMessage(_Message):
    """Legacy function result, identified by name alone."""

    name: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CustomMessage(_Message):
    """A chat role, or a provider-defined message with its own type tag."""

    role: str | None = None
    type: str | None = None

    def __post_init__(self) -> None:
        _Snapshot.__post_init__(self)
        if self.role is None and self.type is None:
            raise ValueError("CustomMessage requires at least one of 'role' or 'type'")


@dataclass(frozen=True, slots=True, kw_only=True)
class RemoveMessage(_Message):
    """Remove a message by ID, including the reducer's remove-all sentinel."""

    id: str


type Message = SystemMessage | HumanMessage | AssistantMessage | ToolMessage | FunctionMessage | CustomMessage | RemoveMessage
