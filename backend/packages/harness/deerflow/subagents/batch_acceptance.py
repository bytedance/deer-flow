"""Run the existing checklist for a durable item without a parent tool runtime."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from deerflow.config.app_config import AppConfig
from deerflow.subagents.acceptance_checks import AcceptanceVerdict, check_acceptance_criteria, parse_file_criterion
from deerflow.subagents.batch_runtime import batch_execution_owner
from deerflow.subagents.report_contract import normalize_acceptance_criteria

if TYPE_CHECKING:
    from deerflow.authz.provider import Principal

logger = logging.getLogger(__name__)


def _thread_data(thread_id: str, user_id: str) -> dict[str, str]:
    from deerflow.config.paths import get_paths

    paths = get_paths()
    return {
        "workspace_path": str(paths.sandbox_work_dir(thread_id, user_id=user_id)),
        "uploads_path": str(paths.sandbox_uploads_dir(thread_id, user_id=user_id)),
        "outputs_path": str(paths.sandbox_outputs_dir(thread_id, user_id=user_id)),
    }


async def check_batch_acceptance(
    criteria: list[str],
    *,
    batch: dict[str, Any],
    app_config: AppConfig,
    bash_executions: list[dict[str, Any]] | None,
    principal_resolver: Callable[[], Awaitable[Principal]] | None = None,
) -> AcceptanceVerdict | None:
    from deerflow.authz.principal import normalize_authz_attributes
    from deerflow.authz.provider import Principal
    from deerflow.authz.sandbox_authz import authorize_sandbox_execution_async
    from deerflow.sandbox.lease import SANDBOX_LEASE_OWNER_CONTEXT_KEY, acquire_sandbox_client_lease, run_sync_lifecycle_operation
    from deerflow.sandbox.sandbox_provider import get_sandbox_provider
    from deerflow.sandbox.tools import _share_sandbox_grant

    criteria = await run_sync_lifecycle_operation(normalize_acceptance_criteria, criteria)
    if not criteria:
        return None
    thread_id, user_id = batch["thread_id"], batch["user_id"]
    spec = batch["execution_spec"]
    owner = batch_execution_owner(user_id, spec)
    context = {key: spec.get(key) for key in ("user_role", "oauth_provider", "oauth_id", "channel_user_id", "is_internal", "authz_attributes")}
    context.update(thread_id=thread_id, user_id=owner)
    thread_data = await run_sync_lifecycle_operation(_thread_data, thread_id, user_id)
    runtime = SimpleNamespace(state={"thread_data": thread_data}, context=context, config={"configurable": {"thread_id": thread_id}})
    lease = None
    try:
        # Evidence-only / unsupported conditions need no sandbox. File checks
        # use an authorized, owner-scoped holder of the shared thread sandbox.
        if any(parse_file_criterion(criterion) is not None for criterion in criteria):
            if principal_resolver is not None:
                principal = await principal_resolver()
                if not isinstance(principal, Principal) or principal.user_id != owner:
                    raise PermissionError("Batch acceptance principal does not match its owner")
                context.update(
                    user_role=principal.role,
                    oauth_provider=principal.oauth_provider,
                    oauth_id=principal.oauth_id,
                    channel_user_id=principal.channel_user_id,
                    is_internal=principal.is_internal,
                    authz_attributes=normalize_authz_attributes(principal.attributes),
                )
            else:
                logger.warning(
                    "Batch file acceptance running without a principal resolver; falling back to submission-time claims (thread_id=%s, user_id=%s)",
                    thread_id,
                    user_id,
                )
            await authorize_sandbox_execution_async(context=context, app_config=app_config)
            provider = await run_sync_lifecycle_operation(get_sandbox_provider)
            lease = await acquire_sandbox_client_lease(provider, thread_id, user_id=user_id, owner_prefix="batch-acceptance")
            runtime.state["sandbox"] = {"sandbox_id": lease.sandbox_id}
            context[SANDBOX_LEASE_OWNER_CONTEXT_KEY] = lease.owner_id
        # Drain blocking reads before releasing the holder, including shutdown.
        # The sandbox:execute decision above was made on this event loop; carry
        # it into the worker (context variables propagate into the offload) so
        # neither the leaf gate nor the content read's re-authorization
        # reconstructs a loop-affine provider off-loop.
        with _share_sandbox_grant(runtime, owner) if lease is not None else nullcontext():
            return await run_sync_lifecycle_operation(check_acceptance_criteria, criteria, runtime=runtime, thread_data=thread_data, bash_executions=bash_executions, admission_denied=False)
    finally:
        if lease is not None:
            await lease.release()
