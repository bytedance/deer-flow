"""The verified file reply that started the current run.

Only the host creates these values, from the upload receipts it checked while
admitting the run. Message metadata and tool arguments are never a source.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class AdmittedFile:
    """One file the user submitted through a Human Input Card."""

    field: str
    # Canonical stored name, which can differ from the name the user uploaded.
    filename: str
    # Virtual path, as seen by the Agent's sandbox.
    path: str
    size: int
    sha256: str


class AdmittedFileInput(Protocol):
    """A file-card reply bound to one user, thread, run and message.

    It proves which files the user submitted. It is not consent to send them to
    an external system or to perform any other side effect.
    """

    @property
    def request_id(self) -> str: ...

    @property
    def run_id(self) -> str: ...

    @property
    def message_id(self) -> str: ...

    @property
    def replay(self) -> bool:
        """True when the run regenerates an earlier answer: not a new submission."""
        ...

    @property
    def files(self) -> tuple[AdmittedFile, ...]: ...

    async def read(self, field: str) -> bytes:
        """Return exactly the admitted bytes.

        Raises HostCapabilityError with code ``file_field_not_found`` for a field
        the user did not submit, or ``file_input_changed`` when the stored file
        was changed, replaced or deleted after admission.
        """
        ...
