"""Pin the shared symlink-planting helper's two contracts (TDD for test infra)."""

from __future__ import annotations

from pathlib import Path

import pytest
from support.symlinks import symlink_or_skip


def test_skips_when_symlink_creation_is_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _denied(self: Path, target: Path, *, target_is_directory: bool = False) -> None:
        raise OSError(1314, "privilege not held")

    monkeypatch.setattr(Path, "symlink_to", _denied)

    with pytest.raises(pytest.skip.Exception):
        symlink_or_skip(tmp_path / "link.txt", tmp_path / "real.txt")
