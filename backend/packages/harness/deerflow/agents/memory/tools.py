"""Memory tools for tool-driven memory mode.

Exposes memory_search, memory_get, memory_add, memory_update, memory_delete as
LangChain @tool functions the model can call directly.

When memory.mode == "tool", these tools are registered on the agent. Most
backends omit MemoryMiddleware so the model drives persistence; a backend that
sets ``requires_passive_writes_in_tool_mode`` retains conversation writes while
the tools provide query-aware recall.

Backend-agnostic: every tool goes through the ``MemoryManager`` ABC
(:func:`get_memory_manager`) -- ``search``/``get_memory`` are tier-2 methods;
``create_fact``/``update_fact``/``delete_fact`` are tier-3 hooks with a default
``raise NotImplementedError`` (unsupported -> the tool catches it and returns a
JSON ``error`` instead of crashing). So tool mode works for any backend that
overrides those ops (DeerMem does; noop inherits the raises -> errors).
"""

import json
import logging

from langchain.tools import tool

from deerflow.agents.memory.manager import get_memory_manager
from deerflow.extensions import LoadedExtensions, get_agent_build_extensions, get_bound_agent_build_extensions, resolve_run_extensions
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.tools.types import Runtime

logger = logging.getLogger(__name__)


def _resolve_scope(runtime: Runtime | None = None) -> tuple[str | None, str]:
    """Resolve agent_name and user_id for tool handler scope.

    Tool execution receives user and agent metadata through LangGraph runtime
    context.  Prefer that channel over ContextVar fallback so persistence stays
    scoped correctly across request/task boundaries.
    """
    context = getattr(runtime, "context", None)
    agent_name = None
    if isinstance(context, dict) and context.get("agent_name"):
        agent_name = str(context["agent_name"])
    return agent_name, resolve_runtime_user_id(runtime)


def _memory_content_key(content: str) -> str:
    return content.strip().casefold()


def _agent_scope_error(manager: object, agent_name: str | None, operation: str) -> str | None:
    if agent_name is not None and getattr(manager, "supports_agent_scoped_management", False) is not True:
        return json.dumps({"error": f"memory backend {type(manager).__name__} does not support agent-scoped memory {operation}"})
    return None


def _resolve_tool_memory_manager(
    runtime: Runtime | None,
    bound_extensions: LoadedExtensions | None = None,
):
    ext = resolve_run_extensions(getattr(runtime, "context", None)) or bound_extensions
    if ext is not None and ext is not get_agent_build_extensions():
        return get_memory_manager(extensions=ext)
    return get_memory_manager()


def _make_memory_tools(bound_extensions: LoadedExtensions | None = None) -> list:
    @tool("memory_search", parse_docstring=True)
    def memory_search_tool(
        runtime: Runtime,
        query: str,
        category: str | None = None,
        limit: int = 10,
    ) -> str:
        """Search existing facts by natural language query.

        Use this when you need to check what you already know about the user
        - their preferences, past corrections, context, or any stored facts.

        Args:
            query: Natural language query to match against fact content.
                Case-insensitive substring matching.
            category: Optional category filter (e.g. "preference", "correction",
                "context"). Only facts with this exact category are returned.
            limit: Maximum results to return (default 10).

        Returns:
            JSON string with "results" (list of fact objects) and "count".
            Each fact has id, content, category, confidence, createdAt, and source.
        """
        agent_name, user_id = _resolve_scope(runtime)
        try:
            results = _resolve_tool_memory_manager(runtime, bound_extensions).search(
                query,
                top_k=limit,
                user_id=user_id,
                agent_name=agent_name,
                category=category,
            )
            return json.dumps({"results": results, "count": len(results)}, ensure_ascii=False)
        except Exception as exc:
            logger.exception("memory_search_tool failed")
            return json.dumps({"error": str(exc)})

    @tool("memory_get", parse_docstring=True)
    def memory_get_tool(runtime: Runtime, fact_id: str) -> str:
        """Read one stored fact by its exact ID in the current user and agent scope.

        Use this to revisit a fact whose ID you already know from memory_search
        or memory_add. Use memory_search when you do not know the ID.

        Args:
            fact_id: Exact fact ID returned by memory_search or memory_add.

        Returns:
            JSON string with "fact" containing the stored fact object.
            Missing facts and unsupported backends return "error".
        """
        agent_name, user_id = _resolve_scope(runtime)
        try:
            manager = _resolve_tool_memory_manager(runtime, bound_extensions)
            scope_error = _agent_scope_error(manager, agent_name, "reads")
            if scope_error is not None:
                return scope_error
            try:
                memory = manager.get_memory(user_id=user_id, agent_name=agent_name)
            except NotImplementedError:
                return json.dumps({"error": f"memory backend {type(manager).__name__} does not support get_memory"})
            for fact in memory.get("facts", []):
                if fact.get("id") == fact_id:
                    return json.dumps({"fact": fact}, ensure_ascii=False)
            return json.dumps({"error": f"Fact not found: {fact_id}"})
        except Exception as exc:
            logger.exception("memory_get_tool failed")
            return json.dumps({"error": str(exc)})

    @tool("memory_add", parse_docstring=True)
    def memory_add_tool(
        runtime: Runtime,
        content: str,
        category: str = "context",
        confidence: float = 0.7,
    ) -> str:
        """Store a new fact about the user or conversation context.

        Use this when the user shares something worth remembering for future
        conversations - preferences, corrections, personal details, work context.
        The fact persists across sessions and will be available via memory_search
        and automatic context injection.

        Args:
            content: The fact text to remember. Be specific and factual.
            category: Category label for organization (default "context").
                e.g. "preference", "correction", "behavior", "personal".
            confidence: How certain you are about this fact, 0.0-1.0
                (default 0.7). Use higher values for explicit user statements,
                lower for inferences.

        Returns:
            JSON string with "fact_id" and "status": "added".
            On duplicate content, returns "error" with explanation.
        """
        agent_name, user_id = _resolve_scope(runtime)
        try:
            normalized_content = content.strip()
            if not normalized_content:
                return json.dumps({"error": "empty content"})
            content_key = _memory_content_key(normalized_content)
            manager = _resolve_tool_memory_manager(runtime, bound_extensions)
            scope_error = _agent_scope_error(manager, agent_name, "writes")
            if scope_error is not None:
                return scope_error
            try:
                existing_facts = manager.get_memory(agent_name=agent_name, user_id=user_id).get("facts", [])
            except NotImplementedError:
                # Backends that implement create_fact without get_memory skip only
                # the fast-path pre-check and remain responsible for deduplication.
                existing_facts = []
            # Fast-path duplicate rejection to spare a write attempt in the common
            # case. The authoritative check lives in the backend's create critical
            # section (DeerMem re-checks against a fresh snapshot on every
            # revision-conflict retry in create_memory_fact), so concurrent tool
            # calls for the same user cannot both store the same content.
            if any(_memory_content_key(str(fact.get("content", ""))) == content_key for fact in existing_facts):
                return json.dumps({"error": "Duplicate fact"})

            # create_fact returns (memory_data, fact_id) -- use the id directly rather
            # than re-deriving it by content matching (which would couple the tool to
            # the backend's content normalization and could misreport a storage cap).
            # Unsupported backends raise NotImplementedError (tier-3 default) -> JSON error.
            try:
                _memory_data, fact_id = manager.create_fact(
                    normalized_content,
                    category=category,
                    confidence=confidence,
                    agent_name=agent_name,
                    user_id=user_id,
                )
            except NotImplementedError:
                return json.dumps({"error": f"memory backend {type(manager).__name__} does not support create_fact"})
            if fact_id is None:
                # The configured max_facts policy evicted the new fact; report the
                # capacity result instead of a dangling id.
                return json.dumps({"error": "Fact was not stored because the configured memory.max_facts capacity policy evicted it"})
            return json.dumps({"fact_id": fact_id, "status": "added"})
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        except Exception as exc:
            logger.exception("memory_add_tool failed")
            return json.dumps({"error": str(exc)})

    # Tool mode exposes explicit CRUD, not the passive staleness-review path.
    # The staleness age/category/removal-count guardrails protect automatic
    # middleware cleanup; tool-mode operators opt into model-directed updates
    # and deletes. The docs call out this difference for configuration review.

    @tool("memory_update", parse_docstring=True)
    def memory_update_tool(
        runtime: Runtime,
        fact_id: str,
        content: str | None = None,
        category: str | None = None,
        confidence: float | None = None,
    ) -> str:
        """Update an existing fact. Only provided fields are changed; omitted
        fields stay as-is.

        Use this when a stored fact is outdated, incorrect, or needs refinement.
        First use memory_search to find the fact_id, then update it.

        Args:
            fact_id: Fact ID from memory_search results (required).
            content: New fact text (unchanged if omitted).
            category: New category (unchanged if omitted).
            confidence: New confidence score 0.0-1.0 (unchanged if omitted).

        Returns:
            JSON string with "fact_id" and "status": "updated".
            On invalid fact_id, returns "error" with explanation.
        """
        agent_name, user_id = _resolve_scope(runtime)
        try:
            manager = _resolve_tool_memory_manager(runtime, bound_extensions)
            scope_error = _agent_scope_error(manager, agent_name, "writes")
            if scope_error is not None:
                return scope_error
            try:
                manager.update_fact(
                    fact_id,
                    content=content,
                    category=category,
                    confidence=confidence,
                    agent_name=agent_name,
                    user_id=user_id,
                )
            except NotImplementedError:
                return json.dumps({"error": f"memory backend {type(manager).__name__} does not support update_fact"})
            return json.dumps({"fact_id": fact_id, "status": "updated"})
        except KeyError:
            return json.dumps({"error": f"Fact not found: {fact_id}"})
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        except Exception as exc:
            logger.exception("memory_update_tool failed")
            return json.dumps({"error": str(exc)})

    @tool("memory_delete", parse_docstring=True)
    def memory_delete_tool(runtime: Runtime, fact_id: str) -> str:
        """Delete a fact by its ID.

        Use this when a fact is no longer accurate or relevant. First use
        memory_search to find the fact_id, then delete it.

        Args:
            fact_id: Fact ID to delete (from memory_search results).

        Returns:
            JSON string with "fact_id" and "status": "deleted".
            On invalid fact_id, returns "error" with explanation.
        """
        agent_name, user_id = _resolve_scope(runtime)
        try:
            manager = _resolve_tool_memory_manager(runtime, bound_extensions)
            scope_error = _agent_scope_error(manager, agent_name, "writes")
            if scope_error is not None:
                return scope_error
            try:
                manager.delete_fact(fact_id, agent_name=agent_name, user_id=user_id)
            except NotImplementedError:
                return json.dumps({"error": f"memory backend {type(manager).__name__} does not support delete_fact"})
            return json.dumps({"fact_id": fact_id, "status": "deleted"})
        except KeyError:
            return json.dumps({"error": f"Fact not found: {fact_id}"})
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        except Exception as exc:
            logger.exception("memory_delete_tool failed")
            return json.dumps({"error": str(exc)})

    return [
        memory_search_tool,
        memory_get_tool,
        memory_add_tool,
        memory_update_tool,
        memory_delete_tool,
    ]


(
    memory_search_tool,
    memory_get_tool,
    memory_add_tool,
    memory_update_tool,
    memory_delete_tool,
) = _make_memory_tools(None)


def get_memory_tools(*, extensions: LoadedExtensions | None = None) -> list:
    """Return all memory tools for agent registration.

    Called by agent factory when memory.mode == "tool".
    """
    ext = extensions if extensions is not None else get_bound_agent_build_extensions()
    if ext is not None:
        return _make_memory_tools(ext)
    return [
        memory_search_tool,
        memory_get_tool,
        memory_add_tool,
        memory_update_tool,
        memory_delete_tool,
    ]
