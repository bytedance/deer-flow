"""Deterministic chat model for the opt-in local two-Gateway smoke checks."""

import asyncio
import re
from pathlib import Path
from uuid import uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from deerflow.utils.messages import get_original_user_content_text
from scripts.dev_multi_instance import CANCEL_PROMPT_PREFIX, IDENTITY_PROMPT_PREFIX

_WORKER_ID = uuid4().hex
_PROBE_PROMPT = re.compile(rf"({re.escape(CANCEL_PROMPT_PREFIX)}|{re.escape(IDENTITY_PROMPT_PREFIX)})([0-9a-f]{{32}})(?![0-9a-f])")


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

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        for message in reversed(messages):
            if isinstance(message, HumanMessage):
                text = get_original_user_content_text(message.content, message.additional_kwargs)
                if match := _PROBE_PROMPT.search(text):
                    prefix, token = match.groups()
                    await asyncio.to_thread(self._publish_barrier, token)
                    if prefix == CANCEL_PROMPT_PREFIX:
                        # The deadline bounds the run if the check client disappears.
                        await asyncio.wait_for(asyncio.Future(), timeout=90)
                    break
        return self._generate(messages, stop=stop, **kwargs)
