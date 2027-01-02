"""Lazy imports shared by the standalone LangGraph entrypoints."""

from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def studio_imports() -> Iterator[None]:
    """Report missing Studio packages without masking unrelated import failures."""
    try:
        yield
    except ModuleNotFoundError as exc:
        if (exc.name or "").partition(".")[0] not in {"langgraph_api", "langgraph_runtime", "langgraph_runtime_inmem"}:
            raise
        raise ImportError("Standalone LangGraph Studio requires deerflow-harness[studio]. Run `uv sync --extra studio` in backend/.") from exc
