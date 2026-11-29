"""Provider-neutral snapshots for host-validated custom skill installation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SkillSourceRef:
    """Normalized repository and skill identifiers supplied by the host."""

    source: str
    slug: str

    @property
    def id(self) -> str:
        return f"{self.source}/{self.slug}"


@dataclass(frozen=True)
class SkillSourceFile:
    """One UTF-8 source file decoded by a provider."""

    path: str
    content: bytes

    def __post_init__(self) -> None:
        object.__setattr__(self, "content", bytes(self.content))


@dataclass(frozen=True)
class SkillSourceSnapshot:
    """Provider response; the host validates every file before installation."""

    reference: SkillSourceRef
    source_url: str
    files: Sequence[SkillSourceFile]
    upstream_hash: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "files", tuple(self.files))


class SkillSourceProviderError(Exception):
    """A provider failure safe for the host to project through its source API."""

    def __init__(self, status_code: int, code: str, message: str, *, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retry_after = retry_after


class SkillSourceProvider(Protocol):
    """Optional source resolver; validation and publication stay in the host."""

    def is_available(self) -> bool:
        return False

    async def fetch_snapshot(self, reference: SkillSourceRef) -> SkillSourceSnapshot:
        raise NotImplementedError
