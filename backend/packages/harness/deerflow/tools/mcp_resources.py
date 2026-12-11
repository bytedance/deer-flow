"""Model-facing tool for reading a link through the current run's host capability."""

from langchain.tools import tool
from langchain_core.tools import ToolException

from deerflow.mcp.resources import get_mcp_resource_run
from deerflow.tools.types import Runtime


@tool
async def read_mcp_resource(handle: str, runtime: Runtime) -> str:
    """Read the text of an MCP link using the handle returned by a source tool in this run.

    Call only when you need the resource text. Pass the handle exactly as shown,
    not the resource URI. If the handle is unavailable, call the source tool again.
    """
    run = get_mcp_resource_run(runtime.context)
    if run is None:
        raise ToolException("MCP resource reading is unavailable in this run.")
    return await run.read(handle, runtime)
