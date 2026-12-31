"""On-demand listing of the current lead agent's retained file and image handles."""

from functools import partial

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from deerflow.agents.middlewares.pii_redaction_middleware import redact_text
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.tools.artifact_registry import ARTIFACT_LIST_RESULT_KEY, ArtifactListingType, list_artifact_page
from deerflow.tools.types import Runtime


class _ListArtifactArgs(BaseModel):
    # The tool node injects runtime separately, so input validation leaves checkpoint state alone.
    type: ArtifactListingType | None = Field(default=None, description="Filter to file or image artifacts. Omit to list both.")
    cursor: str | None = Field(default=None, description="The previous page's next_cursor. Keep the same type filter. Omit to start from the newest artifacts.")


def make_list_tool_artifacts_tool(pii_redaction_config: PiiRedactionConfig | None = None) -> StructuredTool:
    redact = partial(redact_text, config=pii_redaction_config)

    def invoke(runtime: Runtime, type: ArtifactListingType | None = None, cursor: str | None = None) -> tuple[str, dict]:
        content = list_artifact_page(runtime.state.get("tool_artifacts"), artifact_type=type, cursor=cursor, redact=redact)
        return content, {ARTIFACT_LIST_RESULT_KEY: True}

    async def ainvoke(runtime: Runtime, type: ArtifactListingType | None = None, cursor: str | None = None) -> tuple[str, dict]:
        return invoke(runtime, type, cursor)

    return StructuredTool.from_function(
        func=invoke,
        coroutine=ainvoke,
        name="list_tool_artifacts",
        args_schema=_ListArtifactArgs,
        description=(
            "List retained file and image artifacts produced by tools in this agent. "
            "Use this when an earlier artifact is missing from the visible handle list or its original tool result is no longer available. "
            "Results are newest first. Pass next_cursor to continue with the same type filter until it is null. "
            "Use returned handles directly in subsequent tool arguments."
        ),
        response_format="content_and_artifact",
    )
