"""Adapt the normal Gateway run routes to a revocable extension capability."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import secrets
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any

from deerflow_extension_api.agent_runs import AgentRun, AgentRunError, ExecutionFence
from fastapi import HTTPException, Request
from pydantic import TypeAdapter, ValidationError

from app.gateway.auth_disabled import AUTH_SOURCE_AUTH_DISABLED, AUTH_SOURCE_SESSION, get_auth_disabled_user, is_auth_disabled
from app.gateway.authz import AuthContext, resolve_route_permissions
from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY, make_origin
from deerflow.runtime.user_context import get_authenticated_user_id, reset_current_user, set_current_user
from deerflow.utils.thread_id import ThreadId

_THREAD_ID = TypeAdapter(ThreadId)


def _configuration_json_default(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=lambda item: json.dumps(item, sort_keys=True, default=_configuration_json_default))
    return str(value)


def _json_object(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    try:
        raw = json.dumps(dict(value), allow_nan=False)
        if len(raw.encode()) > 256 * 1024:
            raise ValueError("payload too large")
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise AgentRunError(422, "Agent run input must be a JSON object of at most 256 KiB") from exc


def _view(response) -> AgentRun:
    return AgentRun(response.thread_id, response.run_id, response.status, response.assistant_id, response.stop_reason)


class GatewayAgentRunsHost:
    """One app lifetime; never retain an HTTP Request or its credentials."""

    def __init__(self, app, *, load_user: Callable[[str], Awaitable[Any]] | None):
        self.app = app
        self.load_user = load_user
        self.active = True
        self.revision_key = secrets.token_bytes(32)

    def close(self) -> None:
        self.active = False

    def bind(self, request: Request):
        # A background task's synthetic authorization must not be re-minted
        # as a general-purpose session handle for the agent it starts.
        if getattr(request.state, "coordination_grant_id", None) is not None:
            return None
        user = getattr(request.state, "user", None)
        auth = getattr(request.state, "auth", None)
        if user is None or auth is None or not auth.is_authenticated:
            return None
        if str(auth.user.id) != str(user.id):
            raise PermissionError("Agent run control requires an authenticated user")
        source = getattr(request.state, "auth_source", None)
        # PAT revocation and internal-owner delegation need separate durable
        # grants. Never turn either into an unrestricted session capability.
        if source not in (AUTH_SOURCE_SESSION, AUTH_SOURCE_AUTH_DISABLED):
            return None
        return _BoundAgentRuns(self, str(user.id), user.token_version, source, frozenset(auth.permissions))

    def capture_batch_authority(self, runs, *, user_id: str) -> dict:
        """Capture only a native batch's existing host grant; never browser input."""
        if not isinstance(runs, _BoundAgentRuns) or runs._host is not self or runs._user_id != user_id or not self.active:
            raise AgentRunError(403, "Batch follow-up requires its originating Agent run authority")
        return {"token_version": runs._token_version, "source": runs._source, "permissions": sorted(runs._permissions)}

    def capture_coordination_authority(self, runs, *, user_id: str) -> dict:
        if not isinstance(runs, _BoundAgentRuns) or runs._host is not self or runs._user_id != user_id:
            raise AgentRunError(403, "Background tasks require the parent run authority")
        authority = runs.capture_authority()
        if authority is None:
            raise AgentRunError(403, "Background tasks require a user session")
        return authority

    async def authorize_cancellation(self, runs, *, user_id: str, required_permissions: frozenset[str]) -> None:
        """Check a caller's live authority before an irreversible cancellation fence is committed.

        A fence outlives the request that asked for it, so the caller's own
        handle must still pass the checks every run operation makes, and must
        hold every permission the cancellation needs afterwards. The handle
        must be one this host issued for the owner. Its issued ceiling is
        intersected with the current policy in one snapshot, and every required
        permission must be present; a delegated handle stays bound by its grant
        validator.
        """
        if not isinstance(runs, _BoundAgentRuns) or runs._host is not self or runs._user_id != user_id:
            raise AgentRunError(403, "Cancellation requires the caller's Agent run authority")
        await runs._require_permissions(required_permissions)

    async def authorize_batch_preview(self, submission) -> None:
        """Require an authenticated owner who can review and resolve the preview."""
        from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY

        runs = submission.preview_authority
        if isinstance(runs, _BoundAgentRuns) and runs._host is self and runs._user_id == submission.user_id and runs._source == AUTH_SOURCE_SESSION:
            _, permissions = await runs._resolve_live_permissions()
        elif runs is None and get_authenticated_user_id() == submission.user_id:
            # The PAT's scopes already authorized the originating run. The
            # account's current permissions decide what it can do in the Web UI.
            user = await self.load_user(submission.user_id) if self.load_user is not None else None
            if user is None or str(user.id) != submission.user_id or user.needs_setup or getattr(user, "disabled", False):
                raise AgentRunError(403, "Batch preview approval requires an active Gateway account.")
            permissions = await resolve_route_permissions(user, is_internal=False)
        else:
            raise AgentRunError(403, "Batch preview approval requires a signed-in Gateway account.")

        for permission in ("threads:read", "threads:write"):
            if permission not in permissions:
                raise AgentRunError(403, f"Permission denied: {permission}")
        if not self.active:
            raise AgentRunError(503, "Agent run host unavailable")
        thread = await self.app.state.thread_store.get(submission.thread_id, user_id=submission.user_id)
        incarnation = submission.execution_spec.get(THREAD_INCARNATION_CONTEXT_KEY)
        if thread is None or not incarnation or incarnation != thread.get("incarnation"):
            raise AgentRunError(404, "Batch preview approval requires an existing thread owned by the signed-in account.")

    async def restore_batch_authority(self, *, user_id: str, grant: dict):
        """Restore a persisted native batch grant with its original permission ceiling."""
        source, version, permissions = grant.get("source"), grant.get("token_version"), grant.get("permissions")
        if source not in (AUTH_SOURCE_SESSION, AUTH_SOURCE_AUTH_DISABLED) or type(version) is not int or not isinstance(permissions, list) or any(not isinstance(value, str) for value in permissions):
            raise AgentRunError(403, "Invalid batch follow-up authority")
        user = get_auth_disabled_user() if source == AUTH_SOURCE_AUTH_DISABLED and is_auth_disabled() else await self.load_user(user_id) if source == AUTH_SOURCE_SESSION and self.load_user is not None else None
        if user is None or str(user.id) != user_id or user.token_version != version or user.needs_setup or getattr(user, "disabled", False):
            raise AgentRunError(403, "Batch follow-up authorization revoked")
        return _BoundAgentRuns(self, user_id, version, source, frozenset(permissions), origin=make_origin("subagent_batch"))

    async def delegated_user_policy(self, user_id, source, *, resolve_permissions=True):
        if source not in (AUTH_SOURCE_SESSION, AUTH_SOURCE_AUTH_DISABLED):
            raise AgentRunError(403, "Invalid delegated authority")
        user = get_auth_disabled_user() if source == AUTH_SOURCE_AUTH_DISABLED and is_auth_disabled() else await self.load_user(user_id) if source == AUTH_SOURCE_SESSION and self.load_user is not None else None
        if user is None or str(user.id) != user_id or user.needs_setup or getattr(user, "disabled", False):
            raise AgentRunError(403, "Delegated authorization revoked")
        return user, frozenset(await resolve_route_permissions(user, is_internal=False)) if resolve_permissions else frozenset()

    @staticmethod
    def _delegated_grant_fields(grant):
        version, permissions = grant.get("token_version"), grant.get("permissions")
        if type(version) is not int or not isinstance(permissions, list) or any(not isinstance(value, str) for value in permissions):
            raise AgentRunError(403, "Invalid delegated authority")
        return version, frozenset(permissions)

    @staticmethod
    def check_delegated_grant(grant, user, current_permissions, required_permissions):
        version, granted_permissions = GatewayAgentRunsHost._delegated_grant_fields(grant)
        if user.token_version != version:
            raise AgentRunError(403, "Delegated authorization revoked")
        if not required_permissions.issubset(granted_permissions.intersection(current_permissions)):
            raise AgentRunError(403, "Delegated authorization lacks required permissions")
        return granted_permissions

    async def restore_delegated_authority(
        self,
        *,
        user_id: str,
        grant: dict,
        validator: Callable[[], Awaitable[None]] | None = None,
        plugin_namespace: str | None = None,
        required_permissions: frozenset[str] = frozenset(),
    ):
        """Restore a persisted delegated grant (e.g. workflow recovery) with its ceiling.

        The grant is the mapping ``capture_authority`` returned at mint time
        (token_version, source, permissions); expiry and revocation are the
        caller's contract, enforced through ``validator`` on every operation
        this handle performs. Restoring re-loads the user row and fails closed
        on a changed token_version, needs_setup or a disabled account, exactly
        like ``restore_batch_authority``; it never creates fresh authority.
        Callers can preflight required permissions against the grant and current
        policy. Host operations still revalidate permissions at use.
        """
        source = grant.get("source")
        version, granted_permissions = self._delegated_grant_fields(grant)
        user, current_permissions = await self.delegated_user_policy(user_id, source, resolve_permissions=bool(required_permissions))
        if user.token_version != version:
            raise AgentRunError(403, "Delegated authorization revoked")
        if not required_permissions.issubset(granted_permissions.intersection(current_permissions)):
            raise AgentRunError(403, "Delegated authorization lacks required permissions")
        return _BoundAgentRuns(
            self,
            user_id,
            user.token_version,
            source,
            granted_permissions,
            plugin_namespace=plugin_namespace,
            origin=make_origin("extension", namespace=plugin_namespace),
            delegation_validator=validator,
        )


class _BoundAgentRuns:
    def __init__(self, host, user_id: str, token_version: int, source: str, permissions: frozenset[str], plugin_namespace: str | None = None, origin: dict | None = None, delegation_validator: Callable[[], Awaitable[None]] | None = None):
        self._host = host
        self._user_id = user_id
        self._token_version = token_version
        self._source = source
        self._permissions = permissions
        self._plugin_namespace = plugin_namespace
        self._origin = origin
        self._delegation_validator = delegation_validator

    def capture_authority(self) -> dict | None:
        """Persistable restorable snapshot of this handle's existing authority.

        Returns the mint-time ceiling (token_version, source, permissions) for
        a host-originated session handle, or None when this handle's authority
        is not restorable. The host never validates the caller here: capture
        only reflects authority the live handle already holds.
        """
        if not self._host.active or self._source not in (AUTH_SOURCE_SESSION, AUTH_SOURCE_AUTH_DISABLED):
            return None
        return {"token_version": self._token_version, "source": self._source, "permissions": sorted(self._permissions)}

    def for_plugin(self, namespace: str):
        if not isinstance(namespace, str) or not namespace or len(namespace) > 96 or ":" in namespace:
            raise AgentRunError(422, "Invalid plugin namespace")
        if self._plugin_namespace is not None:
            if namespace != self._plugin_namespace:
                raise AgentRunError(422, "Agent run handle is already bound to a plugin")
            return self
        return _BoundAgentRuns(self._host, self._user_id, self._token_version, self._source, self._permissions, namespace, self._origin, self._delegation_validator)

    async def _resolve_live_permissions(self):
        if not self._host.active:
            raise AgentRunError(503, "Agent run host unavailable")
        if self._source == AUTH_SOURCE_AUTH_DISABLED:
            user = get_auth_disabled_user() if is_auth_disabled() else None
        else:
            user = await self._host.load_user(self._user_id) if self._host.load_user is not None else None
        if user is None or str(user.id) != self._user_id or user.token_version != self._token_version or user.needs_setup or getattr(user, "disabled", False):
            raise AgentRunError(403, "Agent run authorization revoked")
        if self._delegation_validator is not None:
            try:
                await self._delegation_validator()
            except AgentRunError:
                raise
            except Exception as exc:
                raise AgentRunError(403, "Delegated authorization revoked") from exc
        permissions = self._permissions.intersection(await resolve_route_permissions(user, is_internal=False))
        return user, permissions

    async def _require_permissions(self, required_permissions: frozenset[str]):
        _user, permissions = await self._resolve_live_permissions()
        missing = sorted(required_permissions - permissions)
        if missing:
            raise AgentRunError(403, f"Permission denied: {missing[0]}")
        if not self._host.active:
            raise AgentRunError(503, "Agent run host unavailable")

    @asynccontextmanager
    async def _request(self, permission: str, thread_id: str | None = None):
        user, permissions = await self._resolve_live_permissions()
        if permission not in permissions:
            raise AgentRunError(403, f"Permission denied: {permission}")
        if not self._host.active:
            raise AgentRunError(503, "Agent run host unavailable")
        request = Request({"type": "http", "app": self._host.app, "method": "POST", "path": "/api/threads", "headers": [], "query_string": b"", "state": {}})
        request.state.user = user
        request.state.auth_source = self._source
        request.state.auth = AuthContext(user, list(permissions))
        # Host-set, never HTTP input: threads and runs created through this
        # handle are marked as extension work (activity feed, unread state).
        request.state.run_origin = self._origin or make_origin("extension", namespace=self._plugin_namespace)
        token = set_current_user(user)
        try:
            if thread_id is not None:
                _THREAD_ID.validate_python(thread_id)
                # Read routes historically accept untracked legacy threads.
                # The delegated handle requires a live owned/shared row too.
                store = self._host.app.state.thread_store
                if not await store.check_access(thread_id, self._user_id, require_existing=True):
                    raise AgentRunError(404, "Thread not found")
            yield request
        except HTTPException as exc:
            raise AgentRunError(exc.status_code, str(exc.detail)) from exc
        except ValidationError as exc:
            raise AgentRunError(422, "Invalid Agent run request") from exc
        finally:
            reset_current_user(token)

    async def configuration_evidence(self, *, thread_id, run_id):
        import copy

        from app.gateway.deps import get_run_manager
        from deerflow.runtime.assembly_evidence import EVIDENCE_KEY

        async with self._request("runs:read", thread_id) as request:
            record = await get_run_manager(request).get(run_id, user_id=self._user_id)
            if record is None or record.thread_id != thread_id:
                raise AgentRunError(404, "Run unavailable")
            evidence = (record.metadata or {}).get(EVIDENCE_KEY)
            if not isinstance(evidence, dict) or evidence.get("run_id") != run_id or evidence.get("thread_id") != thread_id:
                raise AgentRunError(409, "Host assembly evidence unavailable")
            return copy.deepcopy(evidence)

    async def validate_artifact_source(self, *, thread_id, run_id, idempotency_key):
        from app.gateway.deps import get_run_manager
        from app.gateway.extension_artifacts import validate_capture_support
        from app.gateway.routers.thread_runs import _scope_http_run_idempotency_key
        from deerflow.utils.file_io import await_drained

        if self._plugin_namespace is None or not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200:
            raise AgentRunError(422, "Artifact registration requires a plugin-scoped execution key")
        async with self._request("runs:read", thread_id) as request:
            run = await get_run_manager(request).get(run_id, user_id=self._user_id)
            key = _scope_http_run_idempotency_key(request, thread_id, f"extension:{self._plugin_namespace}:{idempotency_key}")
            origin = (run.metadata or {}).get(DEERFLOW_ORIGIN_KEY) if run is not None else None
            if run is None or run.thread_id != thread_id or run.status != "running" or run.idempotency_key != key or origin != make_origin("extension", namespace=self._plugin_namespace):
                raise AgentRunError(422, "Register files during the executing team run")
        async with self._request("threads:read", thread_id) as request:
            await await_drained(validate_capture_support(request, self._user_id, thread_id))

    async def read_artifact(self, *, thread_id, path, expected_checkpoint_id=None):
        from app.gateway.extension_artifacts import read_snapshot
        from app.gateway.routers.artifacts import reserve_artifact_write
        from deerflow.runtime.runs.manager import ConflictError
        from deerflow.utils.file_io import await_drained

        async with self._request("threads:read", thread_id) as request:
            try:
                async with reserve_artifact_write(request, thread_id, user_id=self._user_id):
                    if expected_checkpoint_id is not None:
                        if not isinstance(expected_checkpoint_id, str) or not expected_checkpoint_id:
                            raise AgentRunError(422, "Invalid producing checkpoint")
                        state = await self.get_state(thread_id=thread_id)
                        if state.get("checkpoint_id") != expected_checkpoint_id:
                            raise AgentRunError(412, "Producing conversation changed before artifact capture")
                    return await await_drained(read_snapshot(request, self._user_id, thread_id, path))
            except ConflictError as exc:
                raise AgentRunError(409, "Producing conversation is busy") from exc

    async def import_artifact(self, *, thread_id, filename, content):
        from app.gateway.extension_artifacts import import_snapshot
        from app.gateway.routers.artifacts import reserve_artifact_write
        from deerflow.runtime.runs.manager import ConflictError
        from deerflow.utils.file_io import await_drained

        if self._plugin_namespace is None:
            raise AgentRunError(422, "Artifact import requires a plugin-scoped capability")
        async with self._request("threads:write", thread_id) as request:
            try:
                async with reserve_artifact_write(request, thread_id, user_id=self._user_id):
                    return await await_drained(import_snapshot(request, self._user_id, thread_id, self._plugin_namespace, filename, content))
            except ConflictError as exc:
                raise AgentRunError(409, "Recipient conversation is busy") from exc

    async def configuration_revision(self, *, assistant_ids: list[str], durable: bool = False) -> str:
        from deerflow.config.agents_config import load_agent_definition
        from deerflow.config.app_config import get_app_config
        from deerflow.config.extensions_config import get_extensions_config

        if not isinstance(assistant_ids, list) or len(assistant_ids) > 32 or any(not isinstance(name, str) or not name or len(name) > 80 for name in assistant_ids):
            raise AgentRunError(422, "Invalid Agent references")
        names = sorted(set(assistant_ids))
        async with self._request("runs:create"):

            def snapshot():
                agents = {}
                for name in names:
                    if name == "lead_agent":
                        continue
                    try:
                        agent = load_agent_definition(name, user_id=self._user_id)
                    except FileNotFoundError:
                        agent = None
                    agents[name] = [agent.config.model_dump(mode="python"), agent.soul] if agent is not None else None
                value = [get_app_config().model_dump(mode="python"), get_extensions_config().model_dump(mode="python"), names, agents]
                # JSON-mode Pydantic dumps turn sets into arbitrarily ordered lists.
                # Keep set identity until encoding so independent hash seeds agree,
                # while ordered model/tool lists still detect precedence changes.
                raw = json.dumps(value, sort_keys=True, ensure_ascii=True, default=_configuration_json_default).encode()
                key = self._host.revision_key
                if durable:
                    from app.gateway.auth.config import get_auth_config

                    key = hmac.new(get_auth_config().jwt_secret.encode(), b"deerflow:configuration-revision:v1", hashlib.sha256).digest()
                return hmac.new(key, raw, hashlib.sha256).hexdigest()

            return await asyncio.to_thread(snapshot)

    async def create_thread(self, *, assistant_id="lead_agent", thread_id=None, metadata=None, project_id=None) -> str:
        from app.gateway.routers.threads import ThreadCreateRequest, create_thread

        async with self._request("threads:write") as request:
            response = await create_thread(ThreadCreateRequest(assistant_id=assistant_id, thread_id=thread_id, project_id=project_id, metadata=_json_object(metadata) or {}), request)
            return response.thread_id

    async def _start(self, *, thread_id, input=None, resume=None, context=None, idempotency_key=None, execution_fence=None, artifact_imports=None):
        from app.gateway.extension_artifacts import validate_import_receipts
        from app.gateway.routers.thread_runs import create_run
        from app.gateway.run_models import RunCreateRequest
        from app.gateway.services import resolve_thread_assistant_id

        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 200):
            raise AgentRunError(422, "Idempotency key must contain 1 to 200 characters")
        # Copy inputs before the first await; plugin tasks cannot mutate admitted data.
        run_input = _json_object(input)
        run_context = _json_object(context)
        command = _json_object({"resume": resume}) if resume is not None else None
        imports = _json_object({"items": artifact_imports})["items"] if artifact_imports is not None else None
        if imports is not None:
            if self._plugin_namespace is None or resume is not None:
                raise AgentRunError(422, "Artifact admission requires a plugin-scoped new run")
            validate_import_receipts(imports)
        if run_context is not None and any(key in run_context for key in ("agent_name", "is_bootstrap")):
            raise AgentRunError(422, "Agent identity is bound to the thread")
        async with self._request("runs:create", thread_id) as request:
            if imports:
                request.state.extension_artifact_imports = imports
            if execution_fence is not None:
                if not isinstance(execution_fence, ExecutionFence) or self._plugin_namespace is None or execution_fence.namespace != self._plugin_namespace:
                    raise AgentRunError(422, "Execution fence must belong to this plugin")
                from app.gateway.deps import get_run_manager, get_stream_bridge

                if not get_run_manager(request).heartbeat_enabled or getattr(get_stream_bridge(request), "supports_cross_process", False) is not True:
                    raise AgentRunError(503, "Fenced Agent admission requires run heartbeats and a cross-process stream bridge")
                request.state.extension_execution_fence = execution_fence
            assistant_id = await resolve_thread_assistant_id(request, thread_id, fail_closed=True)
            body = RunCreateRequest(assistant_id=assistant_id, input=run_input, command=command, context=run_context, on_disconnect="continue")
            response = await create_run(thread_id, body, request, idempotency_key=f"extension:{self._plugin_namespace or ''}:{idempotency_key}" if idempotency_key is not None else None)
            return _view(response)

    async def start(self, *, thread_id, input, context=None, idempotency_key=None, execution_fence=None, artifact_imports=None) -> AgentRun:
        return await self._start(thread_id=thread_id, input=input, context=context, idempotency_key=idempotency_key, execution_fence=execution_fence, artifact_imports=artifact_imports)

    async def start_coordination_worker(self, *, task_id, execution_id, grant_id):
        from app.gateway.coordination_workers import WORKER_CONTEXT_KEYS
        from app.gateway.run_models import RunCreateRequest
        from app.gateway.services import start_run
        from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_KEY
        from deerflow.persistence.coordination.sql import TaskConflict, TaskNotFound
        from deerflow.persistence.coordination.workers import RUN_KEY_PREFIX
        from deerflow.persistence.thread_meta.base import THREAD_PROJECT_METADATA_KEY

        async with self._request("runs:create") as request:
            try:
                worker, frozen, project_id, saved_settings, channel_origin = await request.app.state.coordination_workers.repo.admission(self._user_id, task_id, execution_id)
            except TaskNotFound as exc:
                raise AgentRunError(404, "Worker task unavailable") from exc
            except TaskConflict as exc:
                raise AgentRunError(409, str(exc)) from exc
        thread_id = worker["thread_id"]
        frozen = dict(frozen)
        planner_input_key = frozen.pop("planner_input_key", None)
        async with self._request("runs:create", thread_id) as request:
            record = await request.app.state.thread_store.get(thread_id, user_id=self._user_id)
            if record is None or record.get("assistant_id") != worker["assistant_id"] or (record.get("metadata") or {}).get(THREAD_PROJECT_METADATA_KEY) != project_id:
                raise AgentRunError(409, "Worker thread binding changed")
            settings = saved_settings or {}
            scope = settings.get("knowledge_scope")
            if scope is not None and (messages := list(frozen.get("messages", []))):
                # Run admission accepts scope on the latest human message only.
                for index in range(len(messages) - 1, -1, -1):
                    message = messages[index]
                    if message.get("role") in ("human", "user") or message.get("type") == "human":
                        messages[index] = {**message, "additional_kwargs": {**(message.get("additional_kwargs") or {}), KNOWLEDGE_SCOPE_KEY: scope}}
                        break
                frozen["messages"] = messages
            context = {key: settings[key] for key in WORKER_CONTEXT_KEYS if key in settings}
            context["subagent_enabled"] = True
            body = RunCreateRequest(
                assistant_id=worker["assistant_id"],
                input=frozen if "messages" in frozen else None,
                command=frozen.get("command"),
                checkpoint_id=frozen.get("checkpoint_id"),
                config={"recursion_limit": settings["recursion_limit"]} if "recursion_limit" in settings else None,
                context=context,
                on_disconnect="continue",
            )
            if channel_origin is not None:
                request.state.run_origin = make_origin("im_channel", provider=channel_origin["provider"])
            request.state.coordination_execution_id = execution_id
            request.state.coordination_grant_id = grant_id
            coordinator_factory = None
            if "expected_revision" in frozen:
                from app.gateway.authz import authorize_model_use
                from app.gateway.coordinator_agent import build_coordinator_factory

                async def check_model_access(app_config):
                    async with self._request("runs:create", thread_id) as model_request:
                        await asyncio.to_thread(authorize_model_use, model_request.state.user, None, is_internal=False, app_config=app_config)

                workers = request.app.state.coordination_workers
                coordinator_factory = build_coordinator_factory(workers, self._user_id, task_id, execution_id, grant_id, worker["assistant_id"], check_model_access)
            record = await start_run(
                body,
                thread_id,
                request,
                require_existing_thread=True,
                idempotency_key=RUN_KEY_PREFIX + execution_id,
                agent_factory_override=coordinator_factory,
                input_message_idempotency_key=planner_input_key,
            )
            return _view(record)

    async def wait_coordination_worker(self, *, thread_id, run_id, timeout=60):
        """Observe the committed terminal status, written after the delivery receipt."""
        from app.gateway.deps import get_run_event_store, get_run_store
        from deerflow.extensions.run_evidence import StoreRunEvidenceReader

        async with asyncio.timeout(timeout):
            delay = 0.25
            while True:
                async with self._request("runs:read", thread_id) as request:
                    evidence = StoreRunEvidenceReader(get_run_store(request), get_run_event_store(request), user_id=self._user_id)
                    row = await evidence.get_run_status(thread_id=thread_id, run_id=run_id)
                    if row is None:
                        raise AgentRunError(404, "Worker run unavailable")
                    if row.status not in ("pending", "running"):
                        return row
                await asyncio.sleep(delay)
                delay = min(delay * 2, 4)

    async def cancel_worker_batch(self, *, thread_id, batch_id):
        from app.gateway.deps import get_subagent_batch_service

        async with self._request("runs:cancel", thread_id) as request:
            await get_subagent_batch_service(request).cancel_batch(batch_id=batch_id, user_id=self._user_id, continuation_authority=self)

    async def coordination_awaiting_reply(self, *, thread_id, run_id):
        from app.gateway.run_inputs import thread_awaiting_reply

        async with self._request("threads:read", thread_id) as request:
            return await thread_awaiting_reply(request, thread_id, worker_run_id=run_id)

    async def coordination_result_text(self, *, thread_id, run_id):
        from app.gateway.conversation_access import _visible_text
        from app.gateway.deps import get_run_event_store

        async with self._request("runs:read", thread_id) as request:
            rows = await get_run_event_store(request).list_messages_by_run(thread_id, run_id, user_id=self._user_id, limit=12)
        for row in reversed(rows):
            if row.get("event_type") in ("llm.ai.response", "ai_message"):
                visible = _visible_text(row, thread_id=thread_id)
                if visible is not None and visible[0] == "assistant":
                    return visible[1][:4000]
        return None

    async def coordination_turn_output(self, *, thread_id, run_id):
        from deerflow.agents.human_input import extract_unanswered_human_input_request

        result_text = await self.coordination_result_text(thread_id=thread_id, run_id=run_id)
        try:
            state = await self.get_state(thread_id=thread_id)
        except AgentRunError as exc:
            if exc.status_code != 404:
                raise
            return result_text, None
        pending = extract_unanswered_human_input_request(state.get("values", {}).get("messages"), include_details=True)
        return result_text, pending if pending and pending["source"] == "ask_clarification" else None

    async def coordination_pending_input(self, *, thread_id):
        from app.gateway.checkpoint_lineage import is_hitl_approval_payload
        from deerflow.agents.human_input import extract_unanswered_human_input_request
        from deerflow.approvals.protocol import combine_approval_payloads

        try:
            state = await self.get_state(thread_id=thread_id)
        except AgentRunError as exc:
            if exc.status_code != 404:
                raise
            return None
        interrupts = [interrupt for task in state.get("tasks", []) for interrupt in task.get("interrupts", []) if isinstance(interrupt, dict)]
        approvals = [interrupt for interrupt in interrupts if is_hitl_approval_payload(interrupt.get("value"))]
        if approvals:
            from app.gateway.hitl_approval import has_waiting_for_input_run

            interrupt_id = approvals[0].get("id")
            payload = combine_approval_payloads([approval["value"] for approval in approvals])
            async with self._request("runs:read", thread_id) as request:
                if not await has_waiting_for_input_run(request, thread_id):
                    payload = {**payload, "allowed_decisions": ["reject"]}
            return {
                "kind": "hitl_approval",
                "resumable_inline": False,
                "request": payload,
                **({"interrupt_id": interrupt_id} if interrupt_id else {}),
            }
        if interrupts:
            value = interrupts[0].get("value")
            interrupt_id = interrupts[0].get("id")
            prompt = value if isinstance(value, str) else next((value[key] for key in ("prompt", "question", "message") if isinstance(value.get(key), str)), None) if isinstance(value, dict) else None
            serialized = json.dumps(value, ensure_ascii=False)
            return {
                "kind": "interrupt",
                "resumable_inline": True,
                "prompt": prompt[:2000] if prompt else None,
                "raw_value": serialized[:2000] if len(serialized) > 2000 else value,
                **({"interrupt_id": interrupt_id} if interrupt_id else {}),
            }
        pending = extract_unanswered_human_input_request(state.get("values", {}).get("messages"), include_details=True)
        if pending is not None:
            return {"kind": "clarification", "resumable_inline": pending.get("input_mode") != "form", "request": pending}
        return None

    async def validate_coordination_resume(self, *, thread_id, value):
        from types import SimpleNamespace

        from app.gateway.deps import get_run_context
        from app.gateway.hitl_approval import validate_resume_request
        from app.gateway.services import build_thread_checkpoint_state_accessor

        async with self._request("runs:create", thread_id) as request:
            accessor, config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id)
            run_context = await asyncio.to_thread(get_run_context, request)
            await validate_resume_request(
                request=request,
                thread_id=thread_id,
                accessor=accessor,
                read_config=config,
                enabled=run_context.app_config.hitl_approval.enabled,
                body=SimpleNamespace(command={"resume": value}),
                worker=True,
            )

    async def coordination_recovery_checkpoint(self, *, thread_id, run_id):
        from app.gateway.deps import get_run_store

        async with self._request("runs:read", thread_id) as request:
            row = await get_run_store(request).get(run_id, user_id=self._user_id)
            if row is None or row["thread_id"] != thread_id or row.get("cancel_requested_at"):
                return None
        try:
            return await self.get_state(thread_id=thread_id)
        except AgentRunError as exc:
            if exc.status_code != 404:
                raise
            # A stopped Run can have no readable checkpoint after restart.
            return None

    async def coordination_approval_pending(self, *, thread_id, checkpoint_id, frozen_input):
        from app.gateway.deps import get_checkpointer
        from app.gateway.hitl_approval import matches_unconsumed_approval, worker_approval_checkpoint

        async with self._request("threads:read", thread_id) as request:
            checkpoint = await worker_approval_checkpoint(get_checkpointer(request), thread_id, checkpoint_id)
            return checkpoint is not None and matches_unconsumed_approval(checkpoint, frozen_input["command"], frozen_input.get("resumed_interrupt_id"))

    async def coordination_artifacts(self, *, thread_id, run_id):
        from app.gateway.artifact_archive import MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_BYTES
        from app.gateway.deps import get_run_event_store
        from app.gateway.extension_artifacts import read_snapshot
        from app.gateway.routers.artifacts import reserve_artifact_write
        from deerflow.constants import DELIVERY_PRESENTATION_TOOL_NAMES
        from deerflow.runtime.runs.manager import ConflictError
        from deerflow.utils.file_io import await_drained

        async with self._request("runs:read", thread_id) as request:
            events = await get_run_event_store(request).list_events(thread_id, run_id, event_types=["run.delivery"], limit=2, user_id=self._user_id)
        if len(events) != 1:
            raise AgentRunError(409, "Run delivery receipt is unavailable")
        by_tool = (events[0].get("content") or {}).get("by_tool")
        if not isinstance(by_tool, dict) or any(not isinstance(paths, list) or any(not isinstance(path, str) for path in paths) for paths in by_tool.values()):
            raise AgentRunError(409, "Invalid run delivery receipt")
        paths = dict.fromkeys(path for tool in DELIVERY_PRESENTATION_TOOL_NAMES for path in by_tool.get(tool, []))
        if not paths:
            return []
        if len(paths) > MAX_FILES:
            raise AgentRunError(422, "Too many task artifacts")
        artifacts = []
        remaining = MAX_TOTAL_BYTES
        async with self._request("threads:read", thread_id) as request:
            try:
                async with reserve_artifact_write(request, thread_id, user_id=self._user_id):
                    for path in paths:
                        content = await await_drained(read_snapshot(request, self._user_id, thread_id, path, max_bytes=min(MAX_FILE_BYTES, remaining)))
                        digest = await asyncio.to_thread(hashlib.sha256, content)
                        artifacts.append((path, digest.hexdigest(), content))
                        remaining -= len(content)
            except ConflictError as exc:
                raise AgentRunError(503, "Worker artifacts are temporarily busy") from exc
        return artifacts

    async def start_coordination_wakeup(self, *, thread_id, thread_incarnation, task_id, event_key, attempt, input, context, config):
        from app.gateway.run_models import RunCreateRequest
        from app.gateway.services import resolve_thread_assistant_id, start_run
        from deerflow.agents.human_input import extract_unanswered_human_input_request
        from deerflow.persistence.coordination.workers import wakeup_run_key

        if self._plugin_namespace != "native-coordination" or self._delegation_validator is None:
            raise AgentRunError(403, "Invalid background task authorization")
        async with self._request("runs:create", thread_id) as request:
            app = request.app
            parent = await app.state.thread_store.get(thread_id, user_id=self._user_id)
            if parent is None or parent.get("incarnation") != thread_incarnation:
                raise AgentRunError(404, "Parent conversation changed")
            recent = await app.state.run_manager.list_by_thread(thread_id, user_id=self._user_id, limit=1)
            if recent and recent[0].status in ("pending", "running"):
                raise AgentRunError(409, "Parent conversation is busy")
            state = await self.get_state(thread_id=thread_id)
            if extract_unanswered_human_input_request(state.get("values", {}).get("messages")) is not None or any(task.get("interrupts") for task in state.get("tasks", [])):
                raise AgentRunError(409, "Parent conversation is waiting for a reply")
            request.state.run_origin = make_origin("coordination_wakeup")
            request.state.coordination_parent_run_id = recent[0].run_id if recent else None
            assistant_id = await resolve_thread_assistant_id(request, thread_id, fail_closed=True)
            wakeup_context = _json_object(context) or {}
            wakeup_context["subagent_enabled"] = False
            wakeup_context.pop("subagent_model_name", None)
            body = RunCreateRequest(assistant_id=assistant_id, input=_json_object(input), context=wakeup_context, config=_json_object(config), on_disconnect="continue")
            record = await start_run(body, thread_id, request, idempotency_key=wakeup_run_key(task_id, event_key, attempt), require_existing_thread=True)
            return _view(record)

    async def start_batch_followup(self, *, thread_id, batch_id, input, context, config, execution_fence, goal_wakeup=None):
        """Native single follow-up; the existing SQL admission fences cancellation."""
        from app.gateway.run_models import RunCreateRequest
        from app.gateway.services import resolve_thread_assistant_id, start_run
        from deerflow.subagents.batch_runtime import BATCH_CONTINUATION_NAMESPACE, batch_continuation_key

        if self._origin != make_origin("subagent_batch") or execution_fence.namespace != BATCH_CONTINUATION_NAMESPACE or execution_fence.resource_id != batch_id:
            raise AgentRunError(403, "Invalid native batch continuation")
        async with self._request("runs:create", thread_id) as request:
            request.state.extension_execution_fence = execution_fence
            assistant_id = await resolve_thread_assistant_id(request, thread_id, fail_closed=True)
            body = RunCreateRequest(
                assistant_id=assistant_id,
                input=_json_object(input),
                context=_json_object(context),
                config=_json_object(config),
                metadata={"batch_goal_wakeup": _json_object(goal_wakeup)} if goal_wakeup is not None else None,
                on_disconnect="continue",
            )
            record = await start_run(body, thread_id, request, idempotency_key=batch_continuation_key(batch_id), require_existing_thread=True)
            return _view(record)

    async def resume(self, *, thread_id, resume, idempotency_key=None) -> AgentRun:
        if resume is None:
            raise AgentRunError(422, "An explicit interrupt response is required")
        return await self._start(thread_id=thread_id, resume=resume, idempotency_key=idempotency_key)

    async def get(self, *, thread_id, run_id) -> AgentRun:
        from app.gateway.routers.thread_runs import get_run

        async with self._request("runs:read", thread_id) as request:
            return _view(await get_run(thread_id, run_id, request))

    async def get_state(self, *, thread_id) -> dict[str, Any]:
        from app.gateway.routers.threads import get_thread_state

        async with self._request("threads:read", thread_id) as request:
            return (await get_thread_state(thread_id, request)).model_dump(mode="json")

    async def send_input(self, *, thread_id, run_id, text, mode, request_id, context=None):
        from app.gateway.run_inputs import RunInputRequest, submit_run_input

        async with self._request("runs:create", thread_id) as request:
            body = RunInputRequest(request_id=request_id, text=text, mode=mode, context=_json_object(context) or {})
            body = body.model_copy(update={"request_id": hashlib.sha256(f"{self._plugin_namespace or 'host'}:{body.request_id}".encode()).hexdigest()})
            return await submit_run_input(thread_id, run_id, body, request)

    async def dispatch_input(self, *, thread_id, run_id, input_id):
        from app.gateway.run_inputs import dispatch_one_input

        async with self._request("runs:create", thread_id) as request:
            return await dispatch_one_input(thread_id, run_id, input_id, request)

    async def list_inputs(self, *, thread_id):
        from app.gateway.routers.thread_runs import get_thread_inputs

        async with self._request("threads:read", thread_id) as request:
            return await get_thread_inputs(thread_id, request)

    async def authorize_control(self, *, thread_id, run_id, clear_goal=False):
        from app.gateway.deps import get_run_manager

        async with self._request("runs:cancel", thread_id) as request:
            run = await get_run_manager(request).get(run_id, user_id=self._user_id)
            if run is None or run.thread_id != thread_id:
                raise AgentRunError(404, "Run unavailable")
            if run.status not in ("pending", "running"):
                raise AgentRunError(409, "Run already stopped")
        if clear_goal:
            async with self._request("threads:write", thread_id):
                pass

    async def cancel(self, *, thread_id, run_id, execution_fence=None) -> None:
        from app.gateway.routers.thread_runs import cancel_run

        async with self._request("runs:cancel", thread_id) as request:
            if execution_fence is not None:
                from app.gateway.deps import get_run_manager
                from deerflow.runtime.runs.manager import ConflictError, RunIdempotencyUnsupported

                if not isinstance(execution_fence, ExecutionFence) or self._plugin_namespace is None or execution_fence.namespace != self._plugin_namespace:
                    raise AgentRunError(422, "Execution fence must belong to this plugin")
                manager = get_run_manager(request)
                run = await manager.get(run_id, user_id=self._user_id)
                if run is None or run.thread_id != thread_id:
                    raise AgentRunError(404, "Run unavailable")
                try:
                    await manager.request_fenced_cancel(run_id, execution_fence=execution_fence, user_id=self._user_id)
                except (ConflictError, RunIdempotencyUnsupported) as exc:
                    raise AgentRunError(409, str(exc)) from exc
            else:
                await cancel_run(thread_id, run_id, request, wait=False, action="interrupt")

    async def wait(self, *, thread_id, run_id, timeout=60) -> AgentRun:
        from app.gateway.deps import get_run_store

        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
            raise AgentRunError(422, "Wait timeout must be between 0 and 3600 seconds")
        async with asyncio.timeout(timeout):
            delay = 0.25
            while True:
                # The worker stages pauses and terminal outcomes in memory before
                # the run store releases the thread for resume or another start.
                async with self._request("runs:read", thread_id) as request:
                    row = await get_run_store(request).get(run_id, user_id=self._user_id)
                    if row is None or row["thread_id"] != thread_id or row.get("operation_kind", "run") != "run":
                        raise AgentRunError(404, f"Run {run_id} not found")
                    if row["status"] not in ("pending", "running") and not await self._blocks_next_run(request, run_id):
                        return AgentRun(thread_id, run_id, row["status"], row.get("assistant_id"), row.get("stop_reason"))
                await asyncio.sleep(delay)
                delay = min(delay * 2, 4)

    async def _blocks_next_run(self, request: Request, run_id: str) -> bool:
        """Whether this process still rejects a new run because of a stored outcome.

        The worker finishes its cleanup, such as the finalization of a scheduled
        goal, after the store commits the status.
        """
        from app.gateway.deps import get_run_manager

        record = await get_run_manager(request).get(run_id, user_id=self._user_id)
        return record is not None and (record.status in ("pending", "running") or record.finalizing or record.scheduled_goal_cleanup_pending)
