"""Source inspect must keep ZIP, extraction, digest, and cleanup IO off-loop."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from deerflow_extension_api import SkillSourceFile, SkillSourceSnapshot
from fastapi import FastAPI, Request

from app.gateway import skill_source
from app.gateway.auth.models import User
from app.gateway.authz import AuthContext
from app.gateway.routers.skills import SkillSourceInspectRequest, inspect_skill_source
from deerflow.config.authorization_config import AuthorizationConfig

_SKILL_MD = "---\nname: find-skills\ndescription: Find useful skills.\n---\n\n# Find skills\n"

pytestmark = pytest.mark.asyncio


def _request(provider) -> Request:
    app = FastAPI()
    app.state.extensions = SimpleNamespace(skill_source_providers=(("skills.sh", provider),))
    user = User(email="admin@example.com", password_hash="x", system_role="admin", id=uuid4())
    request = Request({"type": "http", "headers": [], "state": {}, "app": app})
    request.state.user = user
    request.state.auth = AuthContext(user=user, permissions=["skills:manage"])
    return request


class _FakeProvider:
    def __init__(self, readiness: Path | None = None) -> None:
        self.readiness = readiness

    def is_available(self) -> bool:
        return self.readiness is None or self.readiness.read_text(encoding="utf-8") == "ready"

    async def fetch_snapshot(self, reference):
        return SkillSourceSnapshot(
            reference=reference,
            source_url=f"https://skills.sh/{reference.id}",
            files=[
                SkillSourceFile("SKILL.md", _SKILL_MD.encode()),
                SkillSourceFile("references/guide.md", b"# Guide\n"),
            ],
        )


async def test_source_inspect_archive_work_does_not_block_event_loop(monkeypatch):
    """Drive the real route through a real local temporary .skill archive."""
    created: list[str] = []
    real_mkdtemp = skill_source.tempfile.mkdtemp

    def _mkdtemp(prefix):
        path = real_mkdtemp(prefix)
        created.append(path)
        return path

    monkeypatch.setattr(skill_source.tempfile, "mkdtemp", _mkdtemp)
    config = SimpleNamespace(skill_scan=SimpleNamespace(enabled=False), authorization=AuthorizationConfig(enabled=False))

    response = await inspect_skill_source(_request(_FakeProvider()), SkillSourceInspectRequest(source="vercel-labs/skills@find-skills"), config)

    assert response.file_count == 2
    assert len(response.snapshot_digest) == 64
    assert len(created) == 1
    assert not await asyncio.to_thread(Path(created[0]).exists)


async def test_source_availability_file_reads_do_not_block_event_loop(tmp_path):
    readiness = tmp_path / "ready"
    await asyncio.to_thread(readiness.write_text, "ready", encoding="utf-8")
    provider = _FakeProvider(readiness)
    extensions = SimpleNamespace(skill_source_providers=(("test", provider),))
    config = SimpleNamespace(skill_scan=SimpleNamespace(enabled=False), authorization=AuthorizationConfig(enabled=False))

    assert await skill_source.source_install_available(extensions) is True
    response = await inspect_skill_source(_request(provider), SkillSourceInspectRequest(source="vercel-labs/skills@find-skills"), config)

    assert response.skill_name == "find-skills"
