"""Backend-agnostic contracts for Computer Use desktop operations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class Frame:
    data: bytes
    mime_type: str
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class BackendCapabilities:
    human_input: bool
    stream: bool


@dataclass(frozen=True)
class ObserveRequest:
    window_id: int | None
    query: str | None
    since_latest: bool
    include_screenshot: bool
    max_elements: int
    max_image_dimension: int


@dataclass(frozen=True)
class Observation:
    kind: Literal["windows", "window"]
    text: str
    element_count: int
    truncated: bool
    frame: Frame | None
    window_id: int | None
    backend_ref: str | None


@dataclass(frozen=True)
class ActionRequest:
    kind: Literal["click", "type", "key", "scroll", "drag"]
    window_id: int
    backend_ref: str | None
    element_index: int | None = None
    x: float | None = None
    y: float | None = None
    to_x: float | None = None
    to_y: float | None = None
    button: str = "left"
    count: int = 1
    # Typed text can be a resolved secret (computer_type_secret); keep it out of reprs and logs.
    text: str | None = field(default=None, repr=False)
    key: str | None = None
    modifiers: tuple[str, ...] = ()
    direction: str | None = None
    amount: int = 0


@dataclass(frozen=True)
class ActionOutcome:
    effect: Literal["confirmed", "partial", "unverifiable", "suspected_noop", "none", "unknown"]


@dataclass(frozen=True)
class HumanInputEvent:
    kind: Literal["click", "scroll", "key", "text"]
    x: float | None = None
    y: float | None = None
    button: str = "left"
    count: int = 1
    direction: str | None = None
    amount: int = 0
    key: str | None = None
    modifiers: tuple[str, ...] = ()
    text: str | None = None


class ComputerBackend(ABC):
    """Abstract interface implemented by desktop automation backends."""

    @property
    @abstractmethod
    def name(self) -> str: ...

    @property
    @abstractmethod
    def target_id(self) -> str: ...

    @property
    @abstractmethod
    def capabilities(self) -> BackendCapabilities: ...

    @property
    def supports_in_place_renewal(self) -> bool:
        return True

    @abstractmethod
    async def open(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def observe(self, request: ObserveRequest) -> Observation: ...

    @abstractmethod
    async def act(self, request: ActionRequest) -> ActionOutcome: ...

    @abstractmethod
    async def capture_frame(self) -> Frame: ...

    @abstractmethod
    async def dispatch_human_input(self, event: HumanInputEvent) -> None: ...
