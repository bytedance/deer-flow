"""Deterministic in-memory ComputerBackend implementation for tests."""

from __future__ import annotations

from deerflow.computer.backend import (
    ActionOutcome,
    ActionRequest,
    BackendCapabilities,
    ComputerBackend,
    Frame,
    HumanInputEvent,
    Observation,
    ObserveRequest,
)
from deerflow.computer.errors import ComputerError

_DEFAULT_PNG_1X1 = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"


class FakeComputerBackend(ComputerBackend):
    """Programmable desktop backend double shipped with the harness."""

    def __init__(
        self,
        *,
        name: str = "fake",
        target_id: str = "fake",
        human_input: bool = True,
        stream: bool = True,
        observations: list[Observation | ComputerError] | None = None,
        action_outcomes: list[ActionOutcome | ComputerError] | None = None,
        frames: list[Frame | ComputerError] | None = None,
        fail_open: ComputerError | None = None,
    ) -> None:
        self._name = name
        self._target_id = target_id
        self._capabilities = BackendCapabilities(human_input=human_input, stream=stream)
        self.observations: list[Observation | ComputerError] = list(observations) if observations is not None else []
        self.action_outcomes: list[ActionOutcome | ComputerError] = list(action_outcomes) if action_outcomes is not None else []
        self.frames: list[Frame | ComputerError] = list(frames) if frames is not None else []
        self.calls: list[tuple[str, object]] = []
        self.opened: bool = False
        self.closed: bool = False
        self.fail_open: ComputerError | None = fail_open

    @property
    def name(self) -> str:
        return self._name

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def capabilities(self) -> BackendCapabilities:
        return self._capabilities

    async def open(self) -> None:
        self.calls.append(("open", None))
        if self.fail_open is not None:
            raise self.fail_open
        self.opened = True

    async def close(self) -> None:
        self.calls.append(("close", None))
        self.closed = True

    async def observe(self, request: ObserveRequest) -> Observation:
        self.calls.append(("observe", request))
        if self.observations:
            item = self.observations.pop(0)
            if isinstance(item, ComputerError):
                raise item
            return item
        if request.window_id is None:
            return Observation(
                kind="windows",
                text="",
                element_count=0,
                truncated=False,
                frame=None,
                window_id=None,
                backend_ref=None,
            )
        frame = Frame(data=_DEFAULT_PNG_1X1, mime_type="image/png", width=1, height=1) if request.include_screenshot else None
        return Observation(
            kind="window",
            text="",
            element_count=0,
            truncated=False,
            frame=frame,
            window_id=request.window_id,
            backend_ref="s00000001",
        )

    async def act(self, request: ActionRequest) -> ActionOutcome:
        self.calls.append(("act", request))
        if self.action_outcomes:
            item = self.action_outcomes.pop(0)
            if isinstance(item, ComputerError):
                raise item
            return item
        return ActionOutcome(effect="confirmed")

    async def capture_frame(self) -> Frame:
        self.calls.append(("capture_frame", None))
        if self.frames:
            item = self.frames.pop(0)
            if isinstance(item, ComputerError):
                raise item
            return item
        return Frame(data=_DEFAULT_PNG_1X1, mime_type="image/png", width=1, height=1)

    async def dispatch_human_input(self, event: HumanInputEvent) -> None:
        self.calls.append(("dispatch_human_input", event))
