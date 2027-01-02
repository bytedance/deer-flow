"""Regression: a resumed run reads the activated skill's tool policy off the event loop."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from deerflow.agents.middlewares.skill_activation_middleware import SkillActivationMiddleware
from deerflow.agents.middlewares.skill_tool_policy_middleware import SkillToolPolicyMiddleware
from deerflow.config.app_config import AppConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.skills_config import SkillsConfig
from deerflow.skills.storage import get_or_new_skill_storage

pytestmark = pytest.mark.asyncio


@pytest.fixture
def middleware(tmp_path: Path) -> SkillToolPolicyMiddleware:
    skill_dir = tmp_path / "custom" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo\nallowed-tools: [read_file]\n---\n\n# Demo\n", encoding="utf-8")
    app_config = AppConfig(sandbox=SandboxConfig(use="test"), skills=SkillsConfig(path=str(tmp_path)))
    get_or_new_skill_storage(app_config=app_config)  # one-time import and construction I/O
    return SkillToolPolicyMiddleware(SkillActivationMiddleware(app_config=app_config, slash_source_owner_token="owner"))


async def test_unrecorded_policy_read_does_not_block_event_loop(middleware: SkillToolPolicyMiddleware) -> None:
    request = SimpleNamespace(
        tool_call={"name": "write_file", "args": {}, "id": "call-1"},
        state={"messages": [HumanMessage(content="/demo-skill go", id="msg-1")]},
        runtime=SimpleNamespace(context={}),
    )

    async def handler(_request) -> ToolMessage:
        return ToolMessage(content="written", tool_call_id="call-1", name="write_file")

    # A blocking read on the loop raises inside the storage load, which the
    # policy treats as an unknown policy and refuses. This advisory skill is
    # allowed through only when the read really succeeded.
    result = await middleware.awrap_tool_call(request, handler)

    assert result.content == "written"
