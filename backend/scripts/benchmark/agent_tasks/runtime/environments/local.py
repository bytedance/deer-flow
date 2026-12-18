"""File-only trials have no external resources. The worker checks the actual provider."""

from pathlib import Path

from ...core.environment import FrozenEnvironment


class LocalFiles:
    def __init__(self, profile: FrozenEnvironment):
        self.profile = profile

    def preflight(self) -> FrozenEnvironment:
        return self.profile

    def worker_env(self, prefix: str | None) -> dict[str, str]:
        return {}

    def bind(self, journal: Path, attempt_id: str) -> tuple[dict[str, str], dict[str, str]]:
        return {}, {}

    def inspect(self) -> dict:
        return {}

    def check_cleanup(self) -> list[str]:
        return []
