"""The runner owns attempt identity, crash recovery and the final receipt."""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

from ...core.bundle import ENVIRONMENT_FILE, write_json
from ...core.environment import FrozenEnvironment
from . import adapter_for


class Attempt:
    def __init__(self, directory: Path, profile: FrozenEnvironment, identity: dict):
        self.directory = directory
        self.journal = directory / "environment"
        self.journal.mkdir()
        self.adapter = adapter_for(profile)
        attempt_id = uuid.uuid4().hex
        self.env, resources = self.adapter.bind(self.journal, attempt_id)
        self.prefix = resources.get("prefix")
        self.base = {**identity, "profile": profile.profile, "provider": profile.provider, "attempt_id": attempt_id, **resources}
        write_json(self.journal / "attempt.json", self.base)

    def finish(self) -> str | None:
        """Check cleanup even if a tool swallowed an admission failure or the worker died."""
        receipt = dict(self.base)
        error = None
        try:
            receipt.update(self.adapter.inspect())
            receipt["isolation_verified"] = True
        except (OSError, ValueError, RecursionError):
            receipt["isolation_verified"] = False
            error = "EnvironmentMismatch"
        try:
            recovered = self.adapter.check_cleanup()
            receipt["cleanup"] = {"status": "confirmed", "recovered": recovered}
            if recovered:
                error = "EnvironmentRecovery"
        except (OSError, ValueError, subprocess.SubprocessError):
            receipt["cleanup"] = {"status": "pending"}
            error = "EnvironmentCleanupPending"
        write_json(self.directory / ENVIRONMENT_FILE, receipt)
        return error
