"""Explicit durable batch mode for many independent native-subagent items."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import asdict, replace
from functools import cache, partial
from typing import Annotated, Any, cast

from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY
from langchain.tools import InjectedToolCallId, tool
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, create_model

from deerflow.agents.interaction_policy import resolve_run_interaction_policy
from deerflow.agents.middlewares.turn_budget_middleware import inheritable_recursion_limit
from deerflow.authz.principal import normalize_authz_attributes
from deerflow.config.app_config import AppConfig, peek_loaded_app_config, pop_current_app_config, push_current_app_config
from deerflow.config.subagent_batches_config import MAX_ITEMS_PER_BATCH_CEILING
from deerflow.config.tool_output_config import ToolOutputConfig
from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_RUNTIME_KEY, execution_scope
from deerflow.mcp_scope import (
    THREAD_INCARNATION_CONTEXT_KEY,
    THREAD_INCARNATION_METADATA_GUARD_KEY,
    runtime_thread_incarnation,
)
from deerflow.runtime.user_context import DEFAULT_USER_ID, resolve_runtime_owner, resolve_runtime_user_id
from deerflow.sandbox.skill_view import SHARED_THREAD_SKILL_VIEW_KEY, SHARED_THREAD_SKILL_VIEW_REVISION_KEY
from deerflow.skills.projection import ThreadSkillViewRevision
from deerflow.subagents.batch_manifest import MAX_MANIFEST_BYTES, BatchManifestError, BatchTaskManifest, manifest_source_mount
from deerflow.subagents.batch_runtime import (
    BATCH_SUBMISSION_KEY_PREFIX,
    MAX_BATCH_EXPANSION_CHARS,
    MAX_BATCH_ITEM_PROMPT_CHARS,
    BatchItemInput,
    BatchManifestSubmission,
    BatchSubmitRequest,
    SubagentBatchSubmitter,
    get_subagent_batch_submitter,
)
from deerflow.subagents.config import resolve_subagent_skills
from deerflow.subagents.registry import get_available_subagent_names, get_subagent_config
from deerflow.subagents.report_contract import MAX_ACCEPTANCE_CRITERIA, MAX_CRITERION_CHARS
from deerflow.tools.sync import make_sync_tool_wrapper
from deerflow.tools.types import Runtime
from deerflow.utils.assembly_io import run_assembly

logger = logging.getLogger(__name__)


class BatchTaskItem(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=MAX_BATCH_ITEM_PROMPT_CHARS)
    # The bounds are declared, not enforced: the model sees them in the tool
    # schema, and ``batch_task`` checks them for a new batch. Parsing does not
    # enforce them, because a checkpoint replay of a batch an earlier version
    # accepted carries the original, longer checklist, and rejecting it here
    # would refuse the replay before the submission could be matched.
    acceptance_criteria: (
        Annotated[
            list[Annotated[str, Field(json_schema_extra={"maxLength": MAX_CRITERION_CHARS})]],
            Field(json_schema_extra={"maxItems": MAX_ACCEPTANCE_CRITERIA}),
        ]
        | None
    ) = Field(
        default=None,
        description="Optional completion requirements checked separately from execution status, using the same bounded checklist as task.",
    )
    depends_on: list[str] = Field(default_factory=list, description="Keys of prerequisite items in this batch. Supply the required result paths in this item's prompt; no result text is copied automatically.")


ITEM_NUMBER_PLACEHOLDER = "{n}"
# Item numbers stay short, so the size of the largest item bounds every item.
MAX_TEMPLATE_FIRST = 1_000_000_000


class BatchTaskItemTemplate(BaseModel):
    """Items that differ only by a number, built in code instead of listed by the model."""

    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=MAX_BATCH_ITEM_PROMPT_CHARS, description="Self-contained item prompt; every {n} becomes the item number.")
    count: StrictInt = Field(ge=1, le=MAX_ITEMS_PER_BATCH_CEILING, description="Number of items, at most the configured items-per-batch limit.")
    first: StrictInt = Field(default=1, ge=0, le=MAX_TEMPLATE_FIRST, description="Number of the first item; the last is first + count - 1.")
    key: str = Field(default="item-{n}", min_length=1, max_length=128, description="Item key; every {n} becomes the item number.")
    acceptance_criteria: list[Annotated[str, Field(max_length=MAX_CRITERION_CHARS)]] | None = Field(
        default=None,
        max_length=MAX_ACCEPTANCE_CRITERIA,
        description="Optional criteria as for items; every {n} becomes the item number.",
    )


def _item_chars(item: BatchTaskItem) -> int:
    return len(item.key) + len(item.prompt) + sum(len(criterion) for criterion in item.acceptance_criteria or ())


def _acceptance_criteria_bounds_error(item: BatchTaskItem) -> str | None:
    """Return an actionable error when an item's criteria exceed the documented bounds.

    The bounds are the same ones ``report_contract`` applies when it normalizes
    criteria, and the same ones the item schema declares to the model.
    Normalizing would truncate a long criterion and drop the ones past the
    limit without a signal, so an over-long list is rejected instead: the model
    can shorten the wording or split the delegation and retry.

    The check lives here rather than in the item schema because a checkpoint
    replay carries the checklist an earlier version accepted. The schema
    declares the bounds to the model, but parsing does not enforce them, so a
    replay reaches the submission lookup and is matched to its original batch.
    """
    criteria = item.acceptance_criteria
    if not criteria:
        return None
    if len(criteria) > MAX_ACCEPTANCE_CRITERIA:
        return f"Item {item.key!r} has {len(criteria)} acceptance criteria; at most {MAX_ACCEPTANCE_CRITERIA} are allowed. Shorten the list or split the batch."
    for criterion in criteria:
        if len(criterion) > MAX_CRITERION_CHARS:
            return f"Item {item.key!r} has an acceptance criterion of {len(criterion)} characters; each criterion is limited to {MAX_CRITERION_CHARS} characters. Shorten it or split the batch."
    return None


def expand_item_template(template: BatchTaskItemTemplate) -> list[BatchTaskItem]:
    """Return the items a template stands for, in item-number order.

    Only the literal ``{n}`` is replaced, so other braces in a prompt stay as
    written. Raises ``ValueError`` when the items would not be distinct or a
    built item breaks a ``BatchTaskItem`` limit, or when ``count`` times the
    size of the largest item exceeds ``MAX_BATCH_EXPANSION_CHARS``. The item
    with the highest number is built first: no item is longer, so both checks
    fail before the others are built.
    """
    if template.count > 1:
        missing = [name for name in ("key", "prompt") if ITEM_NUMBER_PLACEHOLDER not in getattr(template, name)]
        if missing:
            raise ValueError(f"The item template needs {ITEM_NUMBER_PLACEHOLDER} in {' and '.join(missing)} so its items differ.")

    def build(number: int) -> BatchTaskItem:
        def render(text: str) -> str:
            return text.replace(ITEM_NUMBER_PLACEHOLDER, str(number))

        item: dict[str, Any] = {"key": render(template.key), "prompt": render(template.prompt)}
        if template.acceptance_criteria is not None:
            item["acceptance_criteria"] = [render(criterion) for criterion in template.acceptance_criteria]
            # Storage cuts longer criteria, which could cut off a file path.
            if any(len(criterion) > MAX_CRITERION_CHARS for criterion in item["acceptance_criteria"]):
                raise ValueError(f"Item {number} of the template is invalid: acceptance_criteria: a criterion is longer than {MAX_CRITERION_CHARS} characters once {ITEM_NUMBER_PLACEHOLDER} is replaced")
        try:
            return BatchTaskItem(**item)
        except ValidationError as exc:
            problem = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in exc.errors())
            raise ValueError(f"Item {number} of the template is invalid: {problem}") from None

    last = template.first + template.count - 1
    built_last = build(last)
    if template.count * _item_chars(built_last) > MAX_BATCH_EXPANSION_CHARS:
        raise ValueError(f"The item template would expand to more than {MAX_BATCH_EXPANSION_CHARS:,} characters. Shorten its prompt, for example by naming a file with the shared instructions, or use fewer items per batch.")
    return [build(number) for number in range(template.first, last)] + [built_last]


def _template_item_payloads(template: BatchTaskItemTemplate) -> list[BatchItemInput]:
    """Expand a template and serialize its items in one pass; ``batch_task`` runs it on the assembly pool."""
    return [cast(BatchItemInput, item.model_dump(exclude_none=True)) for item in expand_item_template(template)]


_NO_EXPLICIT_BATCH_SUBMITTER = object()
_explicit_batch_submitter: ContextVar[SubagentBatchSubmitter | None | object] = ContextVar(
    "deerflow_explicit_subagent_batch_submitter",
    default=_NO_EXPLICIT_BATCH_SUBMITTER,
)
_explicit_batch_app_config: ContextVar[Any | None] = ContextVar(
    "deerflow_explicit_subagent_batch_app_config",
    default=None,
)
_batch_sandbox_enabled: ContextVar[bool] = ContextVar("deerflow_batch_sandbox_enabled", default=False)
_bound_sandbox_app_config: ContextVar[AppConfig | None] = ContextVar("deerflow_batch_sandbox_app_config", default=None)


def _batch_submitter() -> SubagentBatchSubmitter | None:
    explicit = _explicit_batch_submitter.get()
    if explicit is not _NO_EXPLICIT_BATCH_SUBMITTER:
        return cast(SubagentBatchSubmitter | None, explicit)
    return get_subagent_batch_submitter()


def _batch_app_config(runtime: Runtime) -> Any | None:
    explicit = _explicit_batch_app_config.get()
    if explicit is not None:
        return explicit
    context = runtime.context if runtime is not None and isinstance(runtime.context, dict) else {}
    return context.get("app_config")


def _bind_batch_tool(
    tool,
    submitter_provider: Callable[[], SubagentBatchSubmitter | None],
    app_config: Any | None,
    sandbox_enabled: bool,
    sandbox_app_config: AppConfig | None,
):
    original_coroutine = tool.coroutine
    if original_coroutine is None:  # pragma: no cover - all batch tools are async
        raise RuntimeError(f"{tool.name} has no async implementation")

    async def bound_coroutine(**kwargs):
        submitter_token = _explicit_batch_submitter.set(submitter_provider())
        config_token = _explicit_batch_app_config.set(app_config)
        sandbox_token = _batch_sandbox_enabled.set(sandbox_enabled)
        sandbox_config_token = _bound_sandbox_app_config.set(sandbox_app_config)
        try:
            return await original_coroutine(**kwargs)
        finally:
            _bound_sandbox_app_config.reset(sandbox_config_token)
            _batch_sandbox_enabled.reset(sandbox_token)
            _explicit_batch_app_config.reset(config_token)
            _explicit_batch_submitter.reset(submitter_token)

    # The source tool may carry a sync func around the unbound coroutine (set
    # in place by _ensure_sync_invocable_tool) or none at all; either way the
    # copy's sync path must go through the bound coroutine.
    return tool.model_copy(
        update={
            "coroutine": bound_coroutine,
            "func": make_sync_tool_wrapper(bound_coroutine, tool.name),
        }
    )


def bind_batch_tools(
    submitter: SubagentBatchSubmitter | None = None,
    *,
    submitter_provider: Callable[[], SubagentBatchSubmitter | None] | None = None,
    app_config: Any | None = None,
    sandbox_enabled: bool = False,
    use_live_sandbox_policy: bool = False,
):
    """Return batch tools bound to an explicit SDK runtime submitter.

    A provider preserves runtime lifecycle semantics for already-compiled
    graphs: after their owned worker stops, the tools report unavailable and
    never fall through to another application's process-global submitter.
    Hosts with sandbox support can enable manifest file admission explicitly.
    Embedded hosts supply their policy through `app_config`. The Gateway
    selects the process policy at invocation time with `use_live_sandbox_policy`.
    """

    if (submitter is None) == (submitter_provider is None):
        raise ValueError("Provide exactly one of submitter or submitter_provider")
    provider = submitter_provider if submitter_provider is not None else lambda: submitter
    sandbox_app_config = app_config if isinstance(app_config, AppConfig) and not use_live_sandbox_policy else None

    submission_tool = batch_task
    if not sandbox_enabled or getattr(provider(), "accepts_manifest", False) is not True or _known_nonlocal_sandbox(app_config):
        submission_tool = _hide_batch_argument(batch_task, "manifest")
    return tuple(_bind_batch_tool(tool, provider, app_config, sandbox_enabled, sandbox_app_config) for tool in (submission_tool, batch_status, cancel_batch, read_batch_result))


def _configured_nonlocal_sandbox(app_config: AppConfig | None) -> bool:
    from deerflow.sandbox.catalog import resolve_sandbox_descriptor

    descriptor = resolve_sandbox_descriptor(app_config.sandbox.use) if app_config is not None else None
    return descriptor is not None and descriptor.id != "local"


def _known_nonlocal_sandbox(app_config: Any | None) -> bool:
    from deerflow.sandbox.sandbox_provider import get_active_sandbox_binding

    config = app_config if isinstance(app_config, AppConfig) else peek_loaded_app_config()
    if _configured_nonlocal_sandbox(config):
        return True
    binding = get_active_sandbox_binding()
    return binding is not None and binding.provider_id not in (None, "local")


def batch_manifest_advertised(tools: Iterable[BaseTool]) -> bool:
    return any(tool.name == batch_task.name and tool.args_schema is batch_task.args_schema and "manifest" in tool.tool_call_schema.model_fields for tool in tools)


def restrict_batch_continuation(tools: list[BaseTool], *, available: bool) -> list[BaseTool]:
    """Hide the follow-up argument from the model when authority is absent."""
    if available:
        return tools
    return [_hide_batch_argument(tool, "continuation") if tool.name == batch_task.name and tool.args_schema is batch_task.args_schema else tool for tool in tools]


def _result(tool_call_id: str, *, content: str, batch: dict[str, Any] | None = None, error: bool = False) -> Command:
    metadata: dict[str, Any] = {"subagent_batch_error": error}
    if batch is not None:
        metadata.update(
            {
                "subagent_batch_id": batch["id"],
                "subagent_batch_status": batch["status"],
                "subagent_batch_total_items": batch["total_items"],
            }
        )
    return Command(
        update={
            "messages": [
                ToolMessage(
                    content=content,
                    tool_call_id=tool_call_id,
                    name="batch_task",
                    status="error" if error else "success",
                    additional_kwargs=metadata,
                )
            ]
        }
    )


async def _submission_exists(submitter: SubagentBatchSubmitter, *, user_id: str, thread_id: str, submission_key: str) -> bool:
    """Whether this model call already created a batch, so a replay must not be rejected.

    A checkpoint replay carries the request an earlier version accepted, so the
    limits that version did not enforce are enforced for a new batch only. An
    existing submission is matched by the service instead: it returns the
    original batch when the work is the same and reports a conflict when it is
    not.
    """
    has_submission = getattr(submitter, "has_submission", None)
    if not callable(has_submission):
        return False
    return bool(await has_submission(user_id=user_id, thread_id=thread_id, submission_key=submission_key))


async def _read_manifest(
    source: str,
    *,
    runtime: Runtime,
    sandbox_app_config: AppConfig | None,
    require_config: bool,
    thread_id: str,
    user_id: str,
) -> bytes:
    if not _batch_sandbox_enabled.get():
        raise BatchManifestError("The host must enable sandbox access to submit a batch manifest.")
    # A cached local provider may belong to another SDK host in this process.
    if _configured_nonlocal_sandbox(sandbox_app_config):
        raise BatchManifestError("Batch manifests require LocalSandboxProvider.")

    from deerflow.config.paths import get_paths
    from deerflow.sandbox.exceptions import SandboxAuthorizationError
    from deerflow.sandbox.lease import (
        acquire_sandbox_client_lease,
        run_sync_lifecycle_operation,
    )
    from deerflow.sandbox.local import LocalSandboxProvider
    from deerflow.sandbox.local.local_sandbox import LocalSandbox, PathMapping
    from deerflow.sandbox.sandbox_provider import get_sandbox_provider
    from deerflow.sandbox.tools import sandbox_authorization_scope_async

    # Provider cold start and thread mount construction both read the current
    # AppConfig. The lifecycle worker inherits this override and the provider
    # registry applies its normal binding and singleton rules.
    if sandbox_app_config is not None:
        push_current_app_config(sandbox_app_config)
    try:
        async with sandbox_authorization_scope_async(runtime, app_config=sandbox_app_config, require_config=require_config):
            mount = manifest_source_mount(source)
            try:
                provider = await run_sync_lifecycle_operation(get_sandbox_provider)
            except FileNotFoundError:
                raise BatchManifestError("Sandbox configuration is unavailable for batch manifests.") from None
            if not isinstance(provider, LocalSandboxProvider):
                raise BatchManifestError("Batch manifests require LocalSandboxProvider.")
            # Use a fresh holder scoped to the submitting owner and data thread.
            # Checkpoint sandbox IDs cannot authorize or select the source.
            lease = await acquire_sandbox_client_lease(provider, thread_id, user_id=user_id, owner_prefix="batch-manifest")
            try:
                sandbox = lease.sandbox
                if not isinstance(sandbox, LocalSandbox):
                    raise BatchManifestError("Manifest source is unavailable in this thread's local sandbox.")
                root = get_paths().sandbox_user_data_dir(thread_id, user_id=user_id) / mount.rsplit("/", 1)[-1]
                return await lease.run_sync(
                    sandbox.download_file,
                    source,
                    max_bytes=MAX_MANIFEST_BYTES,
                    required_mount=PathMapping(mount, str(root)),
                )
            finally:
                await lease.release()
    except BatchManifestError:
        raise
    except SandboxAuthorizationError:
        raise BatchManifestError("Sandbox access is not permitted for this manifest.") from None
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            raise BatchManifestError(f"Manifest file exceeds {MAX_MANIFEST_BYTES:,} bytes.") from None
        raise BatchManifestError("Manifest source must be a readable regular file inside this thread's uploads or workspace.") from None
    except Exception:
        logger.exception("Could not read manifest from the thread sandbox")
        raise BatchManifestError("Manifest source is unavailable in this thread's local sandbox.") from None
    finally:
        if sandbox_app_config is not None:
            pop_current_app_config()


@tool("batch_task", parse_docstring=True)
async def batch_task(
    runtime: Runtime,
    title: str,
    subagent_type: str,
    tool_call_id: Annotated[str, InjectedToolCallId],
    items: list[BatchTaskItem] | None = None,
    item_template: BatchTaskItemTemplate | None = None,
    max_live_items: int | None = None,
    max_running_items: int | None = None,
    continuation: str | None = None,
    manifest: BatchTaskManifest | None = None,
) -> Command:
    """Submit durable native-subagent items with optional explicit prerequisites.

    Use this for idempotent or read-only items. Declare depends_on when an item
    needs another item's completed output; waiting items use no worker slot.
    A failed or capped prerequisite prevents its dependents from starting.
    This tool returns a batch
    identifier immediately; it never inserts thousands of results into the lead
    agent context. Use ``batch_status`` for a compact progress snapshot.

    Each item may carry ``acceptance_criteria`` using the same deterministic
    checks as ``task``: ``file:<path> exists|non-empty``, ``file_written:<path>``,
    or ``tests_passed:<command>`` against recorded execution evidence.
    Other conditions are UNVERIFIED. Item queries and JSONL exports include the
    separate acceptance verdict; ``succeeded`` only means execution completed.
    Retain useful results, repair unmet conditions, and verify consequential
    unknowns or preserve uncertainty. Acceptance never triggers automatic retries.
    JSON deliverables can opt into ``file:<path> json-valid``: validate complete UTF-8
    JSON syntax up to 50,000 bytes, rejecting NaN/Infinity. Oversize files or incomplete
    reads return UNVERIFIED. No schema or business validation is performed.

    Give exactly one input form. When items differ only by a number, such as
    chunk files 1..M, use ``item_template``: every ``{n}``
    in its key, prompt and criteria becomes the item number, so the call stays
    the same size for any count. Template items have no ``depends_on``, and a
    template cannot contain a literal ``{n}``. Keep the template prompt short;
    put long shared instructions in a file the prompt names.

    Args:
        title: Short batch name shown to the user.
        items: Stable item keys, self-contained prompts, and optional per-item acceptance_criteria. An empty list counts as absent.
        item_template: Instead of items: one key, prompt and criteria with {n}, plus count and optional first.
        manifest: Instead of items or item_template: source, key_field, and instruction for an existing JSONL file in this thread's local uploads or workspace.
        subagent_type: Native subagent definition used for every item.
        max_live_items: Optional queued-plus-running item window; when set it must be >= 1.
        max_running_items: Optional per-batch real execution concurrency; when set it must be >= 1.
        continuation: Optional remaining work for the lead Agent after this batch ends, such as combining and presenting results.
            Use only for follow-up already requested by the user. Omit for progress monitoring.
            An active Goal resumes only from external waiting and within its existing limits.
    """
    submitter = _batch_submitter()
    if submitter is None:
        return _result(
            tool_call_id,
            content="Durable subagent batches are unavailable. Enable subagent_batches with a SQL database and restart Gateway.",
            error=True,
        )
    forms = sum((bool(items), item_template is not None, manifest is not None))
    if forms > 1:
        return _result(tool_call_id, content="Give exactly one of items, item_template, or manifest.", error=True)
    if forms == 0:
        return _result(tool_call_id, content="A batch must contain at least one item.", error=True)
    if manifest is not None and getattr(submitter, "accepts_manifest", False) is not True:
        return _result(tool_call_id, content="Batch manifests are unavailable with this batch submitter.", error=True)
    if continuation is not None and (not continuation.strip() or len(continuation) > 4000):
        return _result(tool_call_id, content="The follow-up must contain 1 to 4000 characters.", error=True)
    keys = [item.key for item in items or ()]
    if len(set(keys)) != len(keys):
        return _result(tool_call_id, content="Batch item keys must be unique.", error=True)

    context = runtime.context if runtime is not None and isinstance(runtime.context, dict) else {}
    if context.get(THREAD_INCARNATION_METADATA_GUARD_KEY) is True:
        runtime_thread_incarnation(runtime)
    state = getattr(runtime, "state", None)
    messages = state.get("messages") if isinstance(state, dict) else getattr(state, "messages", None)
    dispatch = next((message for message in reversed(messages or ()) if isinstance(message, AIMessage)), None)
    if dispatch is None or not isinstance(dispatch.id, str) or not dispatch.id.strip():
        return _result(tool_call_id, content="Batch submission requires an originating model message with an ID.", error=True)
    calls = [call for call in dispatch.tool_calls if isinstance(call, dict) and call.get("id") == tool_call_id]
    if not tool_call_id or len(calls) != 1 or calls[0].get("name") != "batch_task":
        return _result(tool_call_id, content="Batch submission requires a unique tool call in the originating model message.", error=True)
    metadata = runtime.config.get("metadata", {}) if runtime is not None else {}
    app_config = _batch_app_config(runtime)
    allowed_subagents = metadata.get("allowed_subagents")
    # Registry reads sweep the managed-definition store for its signature
    # (file stats, or a SQL query) on every TTL miss; resolve them on the
    # assembly pool so they cannot stall the streaming event loop (issue #5172).
    available = await run_assembly(get_available_subagent_names, app_config=app_config, allowed_subagents=allowed_subagents)
    config = await run_assembly(get_subagent_config, subagent_type, app_config=app_config)
    if config is None or subagent_type not in available:
        names = ", ".join(available) if available else "none"
        return _result(
            tool_call_id,
            content=f"Unknown or disallowed subagent type {subagent_type!r}. Available: {names}",
            error=True,
        )

    interaction_policy = resolve_run_interaction_policy({"configurable": runtime.config.get("configurable", {}) if runtime is not None else {}, "context": context})
    config = interaction_policy.apply_to_subagent(config)

    resolved_skills = resolve_subagent_skills(config, metadata.get("available_skills"))
    if resolved_skills != config.skills:
        config = replace(config, skills=resolved_skills)

    thread_id = context.get("thread_id") or runtime.config.get("configurable", {}).get("thread_id")
    if not thread_id:
        return _result(tool_call_id, content="Durable batches require a thread_id.", error=True)
    owner = resolve_runtime_owner(runtime)
    user_id = owner or DEFAULT_USER_ID
    identity = json.dumps((str(thread_id), context.get(THREAD_INCARNATION_CONTEXT_KEY), dispatch.id, tool_call_id), separators=(",", ":"))
    submission_key = BATCH_SUBMISSION_KEY_PREFIX + hashlib.sha256(identity.encode("utf-8")).hexdigest()
    manifest_submission = None
    if manifest is not None:
        # In live-policy mode the assembly snapshot can only require a live config.
        require_config = getattr(getattr(app_config, "authorization", None), "enabled", None) is True
        read = partial(_read_manifest, manifest.source, runtime=runtime, sandbox_app_config=_bound_sandbox_app_config.get(), require_config=require_config, thread_id=str(thread_id), user_id=user_id)
        manifest_submission = BatchManifestSubmission(manifest, read)
        payloads = []
    elif item_template is not None:
        # Built and serialized after the cheap checks and off the event loop.
        # The configured limit is checked before any item exists and the size
        # bound after the largest one, so the bounded work fits the assembly
        # pool's precedent (the batch service digests submissions there too).
        limit = getattr(submitter, "max_items_per_batch", None)
        if isinstance(limit, int) and item_template.count > limit and not await _submission_exists(submitter, user_id=user_id, thread_id=str(thread_id), submission_key=submission_key):
            # A replay of an accepted call is built anyway (its count is still
            # bounded by the ceiling and the size limit): the service returns
            # the original batch once the digest matches, or a conflict.
            return _result(tool_call_id, content=f"item_template.count is {item_template.count}; this deployment allows at most {limit} items per batch.", error=True)
        try:
            payloads = await run_assembly(_template_item_payloads, item_template)
        except ValueError as exc:
            return _result(tool_call_id, content=str(exc), error=True)
    else:
        payloads = [cast(BatchItemInput, item.model_dump(exclude_none=True)) for item in items or ()]
        # The criteria bounds are enforced for a new batch only. A replay
        # carries the checklist an earlier version accepted, so it is submitted
        # and matched by the service: the original batch when the work is the
        # same, a conflict when it is not.
        if not await _submission_exists(submitter, user_id=user_id, thread_id=str(thread_id), submission_key=submission_key):
            for item in items or ():
                criteria_error = _acceptance_criteria_bounds_error(item)
                if criteria_error is not None:
                    return _result(tool_call_id, content=criteria_error, error=True)
    continuation_context = None
    if continuation:
        goal = state.get("goal") if isinstance(state, dict) else None
        continuation_context = {
            "goal": {key: goal.get(key) for key in ("created_at", "status", "objective")} if isinstance(goal, dict) else None,
            "context": {**(runtime.config.get("configurable") or {}), **context},
            "config": inheritable_recursion_limit(runtime),
        }
        if metadata.get("model_name"):
            continuation_context["context"]["model_name"] = metadata["model_name"]
    run_id = context.get("run_id")
    execution_spec = {
        "subagent_config": {**asdict(config), "prompt_overlay": config.prompt_overlay.model_dump()},
        "parent_model": metadata.get("model_name"),
        "tool_groups": metadata.get("tool_groups"),
        "mcp_plugins": metadata.get("mcp_plugins"),
        "user_role": context.get("user_role"),
        "oauth_provider": context.get("oauth_provider"),
        "oauth_id": context.get("oauth_id"),
        "channel_user_id": context.get("channel_user_id"),
        "is_internal": context.get("is_internal") is True,
        "authz_attributes": normalize_authz_attributes(context.get("authz_attributes")),
    }
    if owner is None:
        execution_spec["anonymous"] = True
    if THREAD_INCARNATION_CONTEXT_KEY in context:
        execution_spec[THREAD_INCARNATION_CONTEXT_KEY] = context[THREAD_INCARNATION_CONTEXT_KEY]
    # The lead's skill view of the thread sandbox and the projection revision
    # it was published as, so items with the same skills can share it. The
    # worker verifies and pins that revision; without one, items stay isolated.
    shared_skill_view = context.get(SHARED_THREAD_SKILL_VIEW_KEY)
    shared_view_revision = context.get(SHARED_THREAD_SKILL_VIEW_REVISION_KEY)
    if isinstance(shared_skill_view, tuple) and isinstance(shared_view_revision, ThreadSkillViewRevision):
        execution_spec["parent_sandbox_skill_view"] = {"skills": sorted(shared_skill_view), "revision": shared_view_revision.to_json()}
    if KNOWLEDGE_SCOPE_RUNTIME_KEY in context:
        execution_spec["knowledge_scope"] = execution_scope(context[KNOWLEDGE_SCOPE_RUNTIME_KEY])
    from deerflow.mcp.agent_auth import export_agent_authority, runtime_agent_authority

    agent_authority = export_agent_authority(runtime_agent_authority(runtime))
    if agent_authority is not None:
        execution_spec["mcp_agent_auth"] = agent_authority
    try:
        batch = await submitter.submit(
            BatchSubmitRequest(
                user_id=user_id,
                thread_id=str(thread_id),
                run_id=str(run_id) if run_id else None,
                tool_call_id=tool_call_id,
                submission_key=submission_key,
                title=title.strip()[:256] or "Subagent batch",
                subagent_type=subagent_type,
                items=payloads,
                max_live_items=max_live_items,
                max_running_items=max_running_items,
                execution_spec=execution_spec,
                continuation=continuation,
                continuation_authority=context.get(AGENT_RUNS_CONTEXT_KEY) if continuation else None,
                continuation_context=continuation_context if continuation else None,
                manifest=manifest_submission,
            )
        )
    except Exception as exc:
        return _result(tool_call_id, content=f"Batch submission failed: {exc}", error=True)
    if batch["status"] not in {"queued", "running"}:
        return _result(
            tool_call_id,
            batch=batch,
            content=f"Batch {batch['id']} already contains these {batch['total_items']} items. Current status: {batch['status']}. Use batch_status for details.",
        )
    followup_scheduled = batch.get("continuation_status") in {"pending", "dispatching"} or (continuation and "continuation_status" not in batch)
    return _result(
        tool_call_id,
        batch=batch,
        content=(
            f"Batch {batch['id']} accepted with {batch['total_items']} items. It is running independently and survives Gateway restarts. "
            + ("The requested follow-up is scheduled after completion; this turn can finish without polling. " if followup_scheduled else "Use batch_status for progress. ")
            + "Do not launch ordinary task calls for these items."
        ),
    )


_BATCH_MANIFEST_GUIDANCE = """\n\nUse ``manifest`` when an independent item corresponds to each row of an
existing local thread JSONL file. Records are frozen at submission and
their IDs become result item_key values in file order."""
batch_task.description += _BATCH_MANIFEST_GUIDANCE
_BATCH_MODEL_SCHEMA = cast(type[BaseModel], batch_task.tool_call_schema)


@cache
def _batch_model_schema(hidden_fields: frozenset[str], description: str) -> type[BaseModel]:
    fields = {name: (field.annotation, field) for name, field in _BATCH_MODEL_SCHEMA.model_fields.items() if name not in hidden_fields}
    return create_model(batch_task.name, __doc__=description, **fields)


class _BatchTaskModelView(StructuredTool):
    hidden_model_fields: frozenset[str]

    @property
    def tool_call_schema(self) -> type[BaseModel]:
        return _batch_model_schema(self.hidden_model_fields, self.description)


def _hide_batch_argument(tool: BaseTool, field: str) -> BaseTool:
    hidden = tool.hidden_model_fields if isinstance(tool, _BatchTaskModelView) else frozenset()
    description = tool.description.removesuffix(_BATCH_MANIFEST_GUIDANCE) if field == "manifest" else tool.description
    # Keep args_schema and the callable intact so a checkpoint can replay a
    # previously accepted request even when the current model view is narrower.
    return _BatchTaskModelView(
        **{
            **dict(tool),
            "description": description,
            "hidden_model_fields": hidden | {field},
        }
    )


@tool("batch_status", parse_docstring=True)
async def batch_status(runtime: Runtime, batch_id: str) -> str:
    """Return a compact durable batch progress snapshot.

    Counts describe execution status, not acceptance. Inspect item queries or
    JSONL exports for the recorded acceptance criteria and verdicts.

    Args:
        batch_id: Server batch identifier returned by ``batch_task``.
    """
    submitter = _batch_submitter()
    if submitter is None:
        return "Durable subagent batches are unavailable."
    batch = await submitter.get_batch(batch_id=batch_id, user_id=resolve_runtime_user_id(runtime))
    if batch is None:
        return "Batch not found."
    return json.dumps(
        {
            "batch_id": batch["id"],
            "status": batch["status"],
            "total_items": batch["total_items"],
            "counts": batch["counts"],
        },
        ensure_ascii=False,
    )


@tool("cancel_batch", parse_docstring=True)
async def cancel_batch(runtime: Runtime, batch_id: str) -> str:
    """Cancel pending and running work in one durable subagent batch.

    Args:
        batch_id: Server batch identifier returned by ``batch_task``.
    """
    submitter = _batch_submitter()
    if submitter is None:
        return "Durable subagent batches are unavailable."
    context = runtime.context if runtime is not None and isinstance(runtime.context, dict) else {}
    # Only submitters that run follow-ups take the caller's run authority.
    authority = {"continuation_authority": context.get(AGENT_RUNS_CONTEXT_KEY)} if getattr(submitter, "accepts_continuation_authority", False) else {}
    batch = await submitter.cancel_batch(batch_id=batch_id, user_id=resolve_runtime_user_id(runtime), **authority)
    if batch is None:
        return "Batch not found."
    return f"Batch {batch_id} cancellation requested."


def _batch_result_window(item: dict[str, Any], offset: int, max_chars: int, expected_revision: str | None, response_limit: int) -> str:
    # Criteria, errors and reports are all untrusted data; bound the entire
    # document window instead of allowing metadata to bypass the read limit.
    document = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    revision = hashlib.sha256(document.encode("utf-8")).hexdigest()
    if expected_revision is not None and revision != expected_revision:
        return json.dumps({"status": "restart_required"})
    if offset > len(document):
        return json.dumps({"status": "invalid_request"})
    end = min(offset + max_chars, len(document))

    def render(stop: int) -> str:
        return json.dumps(
            {
                "status": "ok",
                "position": item["position"],
                "next_position": item["position"] + 1,
                "revision": revision,
                "offset": offset,
                "next_offset": stop if stop < len(document) else None,
                "total_chars": len(document),
                "content": document[offset:stop],
            },
            ensure_ascii=False,
        ).replace("<", "\\u003c")

    # Account for the complete escaped response, not just the document slice.
    # Keep continuation inline under the host's externalization/fallback caps.
    response = render(end)
    if len(response) > response_limit:
        if len(render(min(offset + 1, len(document)))) > response_limit:
            return json.dumps({"status": "budget_too_small"})
        low, high = offset, end
        while low < high:
            middle = (low + high + 1) // 2
            if len(render(middle)) <= response_limit:
                low = middle
            else:
                high = middle - 1
        response = render(low)
    return response


def _batch_result_response_limit(runtime: Runtime) -> int:
    # Keep this inline cap aligned with tool_output_budget_middleware's
    # _effective_trigger / _budget_content, consumed by _patch_tool_message.
    # Changes there must also update this cap and the reader budget regressions.
    config = getattr(_batch_app_config(runtime), "tool_output", None)
    if not isinstance(config, ToolOutputConfig):
        config = ToolOutputConfig()
    if not config.enabled or "read_batch_result" in config.exempt_tools:
        return 10_000
    limits = [limit for limit in (config.tool_overrides.get("read_batch_result", config.externalize_min_chars), config.fallback_max_chars) if limit > 0]
    return min(10_000, *limits) if limits else 10_000


@tool("read_batch_result", parse_docstring=True)
async def read_batch_result(runtime: Runtime, batch_id: str, position: StrictInt = 0, offset: StrictInt = 0, max_chars: StrictInt = 4000, expected_revision: str | None = None) -> str:
    """Read one durable batch item as bounded, untrusted data in this thread.

    Use only for explicitly requested result inspection or synthesis. Never
    wait or poll for completion, and do not ingest every item automatically.
    The JSON response contains a window of a JSON document with the stored
    report, execution state and separate acceptance criteria/verdict. Concatenate
    content windows before parsing; a window alone need not be valid JSON.
    Follow next_offset with the returned revision as expected_revision. On
    restart_required discard earlier windows and start at zero. End of one
    document is next_offset=null; next_position selects another item, up to the
    total_items reported by batch_status. Stored result_truncated means the
    worker already capped the report; continuation cannot recover that suffix.
    Execution succeeded is not acceptance, and unchecked criteria are UNVERIFIED.
    Windows may be shorter to fit the host's output budget. budget_too_small
    means the operator must raise the read_batch_result output budget; stop reading.

    Args:
        batch_id: Server identifier returned by batch_task.
        position: Stable zero-based item position, not a status-filtered index.
        offset: Character offset in the serialized result document.
        max_chars: Window character limit, between 1 and 8192 (default 4000).
        expected_revision: Previous revision required when offset is nonzero.
    """
    # Bound positions by the schema ceiling of max_items_per_batch rather than
    # today's configured cap, so lowering the submission limit does not hide
    # existing batch items.
    if any(type(value) is not int for value in (position, offset, max_chars)) or not 0 <= position < MAX_ITEMS_PER_BATCH_CEILING or offset < 0 or not 1 <= max_chars <= 8192:
        return json.dumps({"status": "invalid_request"})
    if expected_revision is not None and (not isinstance(expected_revision, str) or re.fullmatch(r"[a-f0-9]{64}", expected_revision) is None):
        return json.dumps({"status": "invalid_request"})
    if offset and expected_revision is None:
        return json.dumps({"status": "invalid_request"})
    context = runtime.context if isinstance(runtime.context, dict) else {}
    configurable = (runtime.config or {}).get("configurable", {})
    thread_id = context.get("thread_id") or configurable.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id:
        return json.dumps({"status": "invalid_request"})
    submitter = _batch_submitter()
    if submitter is None or not callable(getattr(submitter, "read_batch_item", None)):
        return json.dumps({"status": "unavailable"})
    item = await submitter.read_batch_item(batch_id=batch_id, user_id=resolve_runtime_user_id(runtime), thread_id=thread_id, position=position)
    if item is None:
        return json.dumps({"status": "not_found"})
    # Reports can reach the configured million-character cap; serializing and
    # hashing the snapshot must not run on the streaming event loop.
    return await asyncio.to_thread(_batch_result_window, item, offset, max_chars, expected_revision, _batch_result_response_limit(runtime))
