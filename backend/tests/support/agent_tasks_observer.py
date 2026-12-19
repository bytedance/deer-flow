"""A test-only model-request observer for the agent-tasks evidence contract.

It is a fixture, not the production observer: a production observer ships as
its own extension package. It contributes through the public extension API
exactly as such a package would, with two placements that share one
collector:

- ``MODEL_LOGICAL`` opens one logical call per decision, outer of retry;
- ``MODEL_PHYSICAL`` records ``model_requests.v1`` facts for every provider
  call, inner of every request-transforming middleware, so a retry is
  recorded again with the next attempt number.

Both pass the request on unchanged and never decide anything. A failure while
recording is noted as a gap and the call proceeds.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from typing import Any

from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages.utils import count_tokens_approximately

from scripts.benchmark.agent_tasks.core.evidence import CallIdentity, ProviderDescriptor, model_request_facts
from scripts.benchmark.agent_tasks.runtime import collector as collector_module

EVIDENCE = "model_requests.v1"
OBSERVER_NAME = "fixture:model-requests"


def descriptor(*, approved: bool = True, scope: tuple[str, ...] = ("lead",), markers: Mapping[str, str] | None = None, version: str = "1") -> ProviderDescriptor:
    return ProviderDescriptor(
        name=OBSERVER_NAME,
        version=version,
        kind="observer",
        provides=(EVIDENCE,),
        scope=scope,  # type: ignore[arg-type]
        digest="0" * 64,
        placement="model_physical",
        params={"markers": dict(markers or {})},
        approved=approved,
    )


def _caller(ctx: Any) -> str:
    scope = getattr(ctx, "scope", AgentScope.LEAD)
    return "lead" if scope == AgentScope.LEAD else f"subagent:{getattr(ctx, 'agent_name', None) or 'unknown'}"


def _run_id(request: Any) -> str | None:
    context = getattr(getattr(request, "runtime", None), "context", None)
    value = context.get("run_id") if isinstance(context, Mapping) else getattr(context, "run_id", None)
    return str(value) if value else None


class LogicalBoundary(AgentMiddleware):
    def __init__(self, caller: str) -> None:
        super().__init__()
        self.caller = caller

    def _open(self) -> None:
        active = collector_module.active()
        if active is not None:
            active.begin_logical_call(self.caller)

    def wrap_model_call(self, request, handler):
        self._open()
        return handler(request)

    async def awrap_model_call(self, request, handler):
        self._open()
        return await handler(request)


class PhysicalObserver(AgentMiddleware):
    def __init__(self, caller: str, identity: dict[str, Any]) -> None:
        super().__init__()
        self.caller = caller
        self.identity = identity
        self.markers = dict(identity.get("params", {}).get("markers", {}))

    def _observe(self, request: Any) -> None:
        active = collector_module.active()
        if active is None:
            return
        try:
            logical, attempt, _ = active.next_attempt(self.caller)
            system = [request.system_message.content] if getattr(request, "system_message", None) is not None else []
            system_message = getattr(request, "system_message", None)
            tools = list(request.tools or [])
            count = partial(count_tokens_approximately, use_usage_metadata_scaling=True)
            facts = model_request_facts(
                request.messages,
                system=system,
                tools=tools,
                markers=self.markers,
                system_messages=[system_message] if system_message is not None else [],
                token_counter=count,
            )
            # ContextBudgetMiddleware charges tool schemas separately. Scaling
            # applies to the whole message list, not the sum of its slices.
            data = facts.model_dump(mode="json")
            tokens = data["tokens"]
            tokens["tools"] = count_tokens_approximately([], tools=tools) if tools else 0
            tokens["guard_total"] = count(request.messages) + (count([system_message]) if system_message else 0) + tokens["tools"]
            call = CallIdentity(run_id=_run_id(request), caller=self.caller, logical_call=logical, attempt=attempt, placement="model_physical")
            active.record(EVIDENCE, OBSERVER_NAME, call, data)
        except Exception as error:  # noqa: BLE001 - an observer never fails the call it observes
            active.note_gap(EVIDENCE, f"observer failed: {type(error).__name__}")

    def wrap_model_call(self, request, handler):
        self._observe(request)
        return handler(request)

    async def awrap_model_call(self, request, handler):
        self._observe(request)
        return await handler(request)


def install(registry: Any, config: Mapping[str, Any]) -> None:
    """The extension entry point, for a runner-owned ``plugins:`` entry.

    ``config["identity"]`` is the planned observer's identity
    (``ProviderDescriptor.identity()``, with the runner's sha256 of this file
    as ``digest``). The contributor registers exactly that identity, so a
    mount with other parameters than the plan's fails the preflight.
    """
    identity = dict(config["identity"])
    provider = ProviderDescriptor.model_validate({**identity, "approved": True})
    if provider.name != OBSERVER_NAME or EVIDENCE not in provider.provides:
        raise ValueError(f"this fixture provides {EVIDENCE} as {OBSERVER_NAME}; the identity names {provider.name}")
    registry.middlewares(ObserverContributor(provider))


class ObserverContributor:
    """The ``MiddlewareContributor`` a fixture extension registers."""

    def __init__(self, provider: ProviderDescriptor) -> None:
        self.identity = provider.identity()
        self.contributions = 0

    def contribute_middlewares(self, app_store: Any, ctx: Any):
        caller = _caller(ctx)
        if caller != "lead" and "subagent" not in self.identity["scope"]:
            return ()
        self.contributions += 1
        active = collector_module.active()
        if active is not None:
            active.register(self.identity)
        return (
            MiddlewarePlacement(LogicalBoundary(caller), Placement.MODEL_LOGICAL, scope=AgentScope.LEAD),
            MiddlewarePlacement(PhysicalObserver(caller, self.identity), Placement.MODEL_PHYSICAL, scope=AgentScope.LEAD),
        )
