"""Deterministic chat model for the opt-in local two-Gateway smoke checks."""

import asyncio
import json
import re
from pathlib import Path
from uuid import uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from scripts.dev_multi_instance import ARTIFACT_PROMPT_PREFIX, CANCEL_PROMPT_PREFIX, IDENTITY_PROMPT_PREFIX, smoke_artifact

from deerflow.agents.middlewares.message_utils import is_genuine_user_message
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.utils.messages import get_original_user_content_text

_WORKER_ID = uuid4().hex
_ARTIFACT_PROMPT = re.compile(rf"{re.escape(ARTIFACT_PROMPT_PREFIX)}([0-9a-f]{{32}})")
_PROBE_PROMPT = re.compile(rf"({re.escape(CANCEL_PROMPT_PREFIX)}|{re.escape(IDENTITY_PROMPT_PREFIX)})([0-9a-f]{{32}})(?![0-9a-f])")


def _write_succeeded(result: ToolMessage) -> bool:
    if result.status != "success" or result.name not in (None, "write_file"):
        return False
    meta = result.additional_kwargs.get(TOOL_META_KEY)
    if meta is not None and (not isinstance(meta, dict) or meta.get("status") != "success" or meta.get("source") != "tool_return"):
        return False
    if result.content == "OK":
        return True
    # tool_result_for_model wraps the tool's text and execution status together.
    try:
        envelope = json.loads(result.content)
    except (TypeError, ValueError):
        return False
    return envelope == {TOOL_META_KEY: {"status": "success", "source": "tool_return"}, "content": "OK"}


class SmokeChatModel(BaseChatModel):
    model: str
    barrier_dir: Path

    @property
    def _llm_type(self) -> str:
        return "deerflow-dev-multi-smoke"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="pong"))])

    def _publish_barrier(self, token: str) -> None:
        self.barrier_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.barrier_dir / f"{token}.tmp"
        temporary.write_text(_WORKER_ID, encoding="ascii")
        temporary.replace(self.barrier_dir / token)

    async def _artifact_reply(self, token: str, turn: list) -> AIMessage:
        path, content = smoke_artifact(token)
        write_id = f"write-{token}"
        steps = [m for m in turn if isinstance(m, (AIMessage, ToolMessage))]
        if not steps:
            await asyncio.to_thread(self._publish_barrier, token)
            return AIMessage(content="", tool_calls=[{"name": "write_file", "id": write_id, "args": {"path": path, "content": content}}])
        match steps:
            case [AIMessage(tool_calls=[{"name": "write_file", "id": call_id}]), ToolMessage() as result]:
                if call_id == result.tool_call_id == write_id and _write_succeeded(result):
                    return AIMessage(content="", tool_calls=[{"name": "present_files", "id": f"present-{token}", "args": {"filepaths": [path]}}])
        # Never retry a failed tool or repeat a presentation. The receipt decides success.
        return AIMessage(content="Smoke run finished.")

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if is_genuine_user_message(message):
                text = get_original_user_content_text(message.content, message.additional_kwargs)
                if match := _ARTIFACT_PROMPT.fullmatch(text):
                    reply = await self._artifact_reply(match[1], messages[index + 1 :])
                    return ChatResult(generations=[ChatGeneration(message=reply)])
                if match := _PROBE_PROMPT.search(text):
                    prefix, token = match.groups()
                    await asyncio.to_thread(self._publish_barrier, token)
                    if prefix == CANCEL_PROMPT_PREFIX:
                        # The deadline bounds the run if the check client disappears.
                        await asyncio.wait_for(asyncio.Future(), timeout=90)
                break
        return self._generate(messages, stop=stop, **kwargs)
