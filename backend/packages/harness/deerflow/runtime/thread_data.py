"""Read thread paths from current and pre-directory-upgrade checkpoints."""

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from langgraph.config import get_config

from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.utils.thread_id import thread_directory_name

if TYPE_CHECKING:
    from deerflow.agents.thread_state import ThreadDataState


def get_thread_data(runtime: object | None, *, state: Mapping | None = None) -> "ThreadDataState | None":
    """Bind legacy managed paths to the run while preserving its configured data root."""
    if state is None:
        state = getattr(runtime, "state", None)
    data = state.get("thread_data") if isinstance(state, Mapping) else None
    if not isinstance(data, dict):
        return None

    # A resumed tool can execute before before_agent refreshes these paths.
    # Translate the stored spelling lexically, before any host filesystem lookup.
    legacy_paths = {}
    for area in ("workspace", "uploads", "outputs"):
        key = f"{area}_path"
        value = data.get(key)
        if not isinstance(value, str):
            continue
        path = Path(value)
        parts = path.parts
        if len(parts) < 4 or parts[-4] != "threads" or parts[-2:] != ("user-data", area):
            continue
        if parts[-3] != parts[-3].lower():
            legacy_paths[key] = path
    if not legacy_paths:
        return data

    context = getattr(runtime, "context", None)
    context_id = context.get("thread_id") if isinstance(context, Mapping) else None
    config = getattr(runtime, "config", None)
    if config is None:
        try:
            config = get_config()
        except RuntimeError:
            config = {}  # Direct embedded invocation outside a graph.
    thread_id = config.get("configurable", {}).get("thread_id") or context_id
    if context_id and thread_id != context_id:
        raise ValueError("Checkpoint thread ID conflicts with the run context")
    name = thread_directory_name(thread_id)
    owner = resolve_runtime_user_id(runtime)
    result = data.copy()
    for key, path in legacy_paths.items():
        parts = path.parts
        if parts[-3] != thread_id:
            raise ValueError("Checkpoint directory does not belong to the running thread")
        if len(parts) >= 6 and parts[-6] == "users" and parts[-5] != owner:
            raise ValueError("Checkpoint directory does not belong to the running user")
        result[key] = str(path.parents[2] / name / "user-data" / path.name)
    return result
