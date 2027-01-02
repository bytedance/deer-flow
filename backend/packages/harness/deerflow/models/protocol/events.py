"""Native streaming events. Only MessageComplete carries a finished response."""

from dataclasses import dataclass

from .messages import AssistantMessage, InvalidToolCall, Metadata, ToolCall, UsageMetadata, _Snapshot


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    text: str
    signature: str | None = None


@dataclass(frozen=True, slots=True)
class ToolCallStart:
    index: int
    id: str | None
    name: str | None


@dataclass(frozen=True, slots=True)
class ToolCallDelta:
    index: int
    args: str


@dataclass(frozen=True, slots=True)
class ToolCallComplete(_Snapshot):
    index: int
    call: ToolCall | InvalidToolCall


@dataclass(frozen=True, slots=True)
class UsageEvent(_Snapshot):
    usage: UsageMetadata


@dataclass(frozen=True, slots=True)
class RefusalEvent:
    refusal: str


@dataclass(frozen=True, slots=True)
class ResponseMetadataEvent(_Snapshot):
    metadata: Metadata


@dataclass(frozen=True, slots=True)
class MessageComplete(_Snapshot):
    message: AssistantMessage


@dataclass(frozen=True, slots=True)
class StreamError:
    message: str
    code: str | None = None


type ModelEvent = TextDelta | ReasoningDelta | ToolCallStart | ToolCallDelta | ToolCallComplete | UsageEvent | RefusalEvent | ResponseMetadataEvent | MessageComplete | StreamError
