import re
from pathlib import Path
from typing import Annotated

from langchain.tools import InjectedToolCallId, tool
from langchain_core.messages import ToolMessage
from langgraph.config import get_config
from langgraph.types import Command

from deerflow.config.paths import VIRTUAL_PATH_PREFIX, current_thread_file_path, get_paths
from deerflow.constants import INTERMEDIATE_ARTIFACTS_KEY
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.tools.types import Runtime

OUTPUTS_VIRTUAL_PREFIX = f"{VIRTUAL_PATH_PREFIX}/outputs"


def _get_thread_id(runtime: Runtime) -> str | None:
    """Resolve the current thread id from runtime context or RunnableConfig."""
    thread_id = runtime.context.get("thread_id") if runtime.context else None
    if thread_id:
        return thread_id

    runtime_config = getattr(runtime, "config", None) or {}
    thread_id = runtime_config.get("configurable", {}).get("thread_id")
    if thread_id:
        return thread_id

    try:
        return get_config().get("configurable", {}).get("thread_id")
    except RuntimeError:
        return None


def _normalize_presented_filepath(
    runtime: Runtime,
    filepath: str,
) -> str:
    """Normalize a presented file path to the `/mnt/user-data/outputs/*` contract.

    Accepts either:
    - A virtual sandbox path such as `/mnt/user-data/outputs/report.md`
    - A host-side thread outputs path such as
      `/app/backend/.deer-flow/threads/<thread>/user-data/outputs/report.md`

    Returns:
        The normalized virtual path.

    Raises:
        ValueError: If runtime metadata is missing or the path is outside the
            current thread's outputs directory.
    """
    if runtime.state is None:
        raise ValueError("Thread runtime state is not available")

    thread_id = _get_thread_id(runtime)
    if not thread_id:
        raise ValueError("Thread ID is not available in runtime context or runtime config")

    thread_data = runtime.state.get("thread_data") or {}
    outputs_path = thread_data.get("outputs_path")
    if not outputs_path:
        raise ValueError("Thread outputs path is not available in runtime state")

    outputs_dir = Path(outputs_path).resolve()
    stripped = filepath.lstrip("/")
    virtual_prefix = VIRTUAL_PATH_PREFIX.lstrip("/")

    if stripped == virtual_prefix or stripped.startswith(virtual_prefix + "/"):
        try:
            actual_path = get_paths().resolve_virtual_path(thread_id, filepath, user_id=resolve_runtime_user_id(runtime))
        except TypeError:
            actual_path = get_paths().resolve_virtual_path(thread_id, filepath)
    else:
        candidate = Path(filepath).expanduser()
        # A resumed tool call can carry a host path rooted at the old outputs directory.
        root_length = len(Path(outputs_path).parts)
        stored_root = Path(*candidate.parts[:root_length])
        if stored_root.parent.parent.name == thread_id and current_thread_file_path(str(stored_root), "outputs") == str(Path(outputs_path)):
            candidate = Path(outputs_path, *candidate.parts[root_length:])
        actual_path = candidate.resolve()

    try:
        relative_path = actual_path.relative_to(outputs_dir)
    except ValueError as exc:
        raise ValueError(f"Only files in {OUTPUTS_VIRTUAL_PREFIX} can be presented: {filepath}") from exc

    return f"{OUTPUTS_VIRTUAL_PREFIX}/{relative_path.as_posix()}"


@tool("present_files", parse_docstring=True)
def present_file_tool(
    runtime: Runtime,
    filepaths: list[str],
    tool_call_id: Annotated[str, InjectedToolCallId],
    intermediate_sha256: dict[str, str] | None = None,
) -> Command:
    """Make files visible to the user for viewing and rendering in the client interface.

    When to use the present_files tool:

    - Making any file available for the user to view, download, or interact with
    - Presenting multiple related files at once
    - After creating files that should be presented to the user

    When NOT to use the present_files tool:
    - When you only need to read file contents for your own processing
    - For temporary files that do not need artifact history (for retained handoff outputs, use intermediate_sha256)

    Notes:
    - You should call this tool after creating files and moving them to the `/mnt/user-data/outputs` directory.
    - This tool can be safely called in parallel with other tools. State updates are handled by a reducer to prevent conflicts.

    Args:
        filepaths: List of absolute file paths to present to the user. **Only** files in `/mnt/user-data/outputs` can be presented.
        intermediate_sha256: Optional map from exact entries in filepaths to their SHA-256 digest. Mark only intermediate outputs intentionally retained for handoff or audit, not final downloads.
            The producing agent or extension supplies the digest of the actual bytes. To present an output later, call present_files without its intermediate marker.
    """
    try:
        normalized_paths = [_normalize_presented_filepath(runtime, filepath) for filepath in filepaths]
        marked = intermediate_sha256 or {}
        if marked and (marked.keys() - set(filepaths) or any(not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) for digest in marked.values())):
            raise ValueError("Intermediate markers require a listed file path and a lowercase SHA-256 digest")
        # A normalized output path has one presentation decision in this
        # call, even if the caller supplied multiple host/virtual aliases.
        decisions: dict[str, str | None] = {}
        for path, normalized in zip(filepaths, normalized_paths, strict=True):
            digest = marked.get(path)
            if normalized in decisions and decisions[normalized] != digest:
                raise ValueError("Conflicting presentation markers for the same output")
            decisions[normalized] = digest
        intermediate = [{"path": path, "sha256": digest} for path, digest in decisions.items() if digest is not None]
    except ValueError as exc:
        return Command(
            update={"messages": [ToolMessage(f"Error: {exc}", tool_call_id=tool_call_id)]},
        )

    # The merge_artifacts reducer will handle merging and deduplication
    return Command(
        update={
            "artifacts": normalized_paths,
            "messages": [
                ToolMessage(
                    "Registered intermediate outputs; final files presented if any" if intermediate else "Successfully presented files",
                    tool_call_id=tool_call_id,
                    additional_kwargs={INTERMEDIATE_ARTIFACTS_KEY: intermediate} if intermediate else {},
                )
            ],
        },
    )
