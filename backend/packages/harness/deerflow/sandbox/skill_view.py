"""Prepare an isolated skill view when an execution first uses a sandbox."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from deerflow.sandbox.exceptions import SandboxRuntimeError

if TYPE_CHECKING:
    from deerflow.config.paths import SkillSandboxScope
    from deerflow.sandbox.sandbox import Sandbox
    from deerflow.sandbox.sandbox_provider import SandboxProvider
    from deerflow.skills.projection import SkillProjectionPaths

DEFERRED_SKILL_VIEW_KEY = "__deferred_sandbox_skill_view"


class DeferredSkillView:
    """Share preparation across one agent execution's parallel tool calls."""

    def __init__(self, scope: SkillSandboxScope, user_id: str, owner_id: str, prepare: Callable[[], SkillProjectionPaths | None]) -> None:
        self.scope = scope
        self.user_id = user_id
        self.owner_id = owner_id
        self._prepare = prepare
        self._projection: SkillProjectionPaths | None = None
        self._synced: Sandbox | None = None
        self._lock = threading.Lock()

    def prepare(self) -> None:
        with self._lock:
            if self._projection is None:
                self._projection = self._prepare()
                if self._projection is None:
                    raise SandboxRuntimeError("The isolated sandbox skill projection is missing")

    def sync(self, provider: SandboxProvider, sandbox: Sandbox) -> None:
        with self._lock:
            if self._synced is sandbox:
                return
            projection = self._projection
            if projection is None:
                raise SandboxRuntimeError("The isolated sandbox skill projection is missing")
            provider.sync_agent_skills(sandbox.id, thread_id=self.scope, user_id=self.user_id, projection=projection)
            self._synced = sandbox
