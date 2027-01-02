"""On-demand listing of the current lead agent's retained file and image handles."""

from functools import partial

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from deerflow.agents.middlewares.pii_redaction_middleware import redact_text
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.config.tool_output_config import ToolOutputConfig
from deerflow.tools.artifact_registry import ARTIFACT_LIST_RESULT_KEY, ArtifactListingType, list_artifact_page
from deerflow.tools.context import ToolExecutionContext
from deerflow.tools.langgraph_adapter import context_tool_from_function

_TOOL_NAME = "list_tool_artifacts"


class _ListArtifactArgs(BaseModel):
    # The tool node injects runtime separately, so input validation leaves checkpoint state alone.
    type: ArtifactListingType | None = Field(default=None, description="Filter to file or image artifacts. Omit to list both.")
    cursor: str | None = Field(default=None, description="The previous page's next_cursor. Keep the same type filter. Omit to start from the newest artifacts.")


def make_list_tool_artifacts_tool(pii_redaction_config: PiiRedactionConfig | None = None, *, tool_output: ToolOutputConfig | None = None) -> StructuredTool:
    redact = partial(redact_text, config=pii_redaction_config)
    max_chars = tool_output.inline_char_limit(_TOOL_NAME) if isinstance(tool_output, ToolOutputConfig) and tool_output.enabled and _TOOL_NAME not in tool_output.exempt_tools else None

    def invoke(runtime: ToolExecutionContext, type: ArtifactListingType | None = None, cursor: str | None = None) -> tuple[str, dict]:
        content = list_artifact_page(runtime.state.get("tool_artifacts"), artifact_type=type, cursor=cursor, redact=redact, max_chars=max_chars)
        return content, {ARTIFACT_LIST_RESULT_KEY: True}

    async def ainvoke(runtime: ToolExecutionContext, type: ArtifactListingType | None = None, cursor: str | None = None) -> tuple[str, dict]:
        return invoke(runtime, type, cursor)

    return context_tool_from_function(
        func=invoke,
        coroutine=ainvoke,
        name=_TOOL_NAME,
        args_schema=_ListArtifactArgs,
        description=(
            "List retained file and image artifacts produced by tools in this agent. "
            "Use this when an earlier artifact is missing from the visible handle list or its original tool result is no longer available. "
            "Results are newest first. Pass next_cursor to continue with the same type filter until it is null. "
            "Use returned handles directly in subsequent tool arguments."
        ),
        response_format="content_and_artifact",
    )
