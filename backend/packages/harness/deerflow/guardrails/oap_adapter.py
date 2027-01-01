"""Adapter for APort's documented ``OAPGuardrailProvider``.

``backend/docs/GUARDRAILS.md`` documents configuring
``aport_guardrails.providers.generic:OAPGuardrailProvider`` directly. Its sync
and async methods return APort's own ``_ProviderResult`` (carrying ``allow``,
``reasons``, ``policy_id``, and ``metadata``) rather than
:class:`~deerflow.guardrails.provider.GuardrailDecision`.

This adapter converts those results into ``GuardrailDecision`` instances while
retaining strict ``type(allow) is bool`` validation so malformed verdicts still
follow the middleware's ``fail_closed`` / ``fail_open`` policy.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from deerflow.guardrails.provider import GuardrailDecision, GuardrailReason, GuardrailRequest

APORT_OAP_PROVIDER_MODULE = "aport_guardrails.providers.generic"
APORT_OAP_PROVIDER_CLASS = "OAPGuardrailProvider"
APORT_OAP_PROVIDER_USE = f"{APORT_OAP_PROVIDER_MODULE}:{APORT_OAP_PROVIDER_CLASS}"

_REQUIRED_RESULT_ATTRS = ("allow", "reasons", "policy_id", "metadata")


def is_aport_oap_provider(provider: object, *, provider_use: str | None = None) -> bool:
    """Return whether *provider* is the documented APort ``OAPGuardrailProvider``."""
    if provider_use == APORT_OAP_PROVIDER_USE:
        return True
    return any(cls.__module__ == APORT_OAP_PROVIDER_MODULE and cls.__name__ == APORT_OAP_PROVIDER_CLASS for cls in type(provider).__mro__)


def _convert_reasons(raw_reasons: object, *, method_name: str) -> list[GuardrailReason]:
    if raw_reasons is None:
        return []
    if isinstance(raw_reasons, (str, bytes, Mapping)) or not isinstance(raw_reasons, Iterable):
        raise TypeError(f"GuardrailProvider.{method_name} returned invalid reasons")
    reasons: list[GuardrailReason] = []
    for item in raw_reasons:
        if isinstance(item, GuardrailReason):
            reasons.append(item)
            continue
        code = getattr(item, "code", None)
        if not isinstance(code, str):
            raise TypeError(f"GuardrailProvider.{method_name} returned reason without a string code")
        message = getattr(item, "message", "")
        if not isinstance(message, str):
            raise TypeError(f"GuardrailProvider.{method_name} returned reason with a non-string message")
        reasons.append(GuardrailReason(code=code, message=message))
    return reasons


def convert_oap_result(result: object, *, method_name: str) -> GuardrailDecision:
    """Convert an APort ``_ProviderResult`` into a validated ``GuardrailDecision``."""
    if isinstance(result, GuardrailDecision):
        if type(result.allow) is not bool:
            raise TypeError(f"GuardrailProvider.{method_name} must return GuardrailDecision with a bool allow")
        return result
    if not all(hasattr(result, attr) for attr in _REQUIRED_RESULT_ATTRS):
        raise TypeError(f"GuardrailProvider.{method_name} must return GuardrailDecision or an APort result with a bool allow")
    allow = result.allow
    if type(allow) is not bool:
        raise TypeError(f"GuardrailProvider.{method_name} must return a bool allow")
    reasons = _convert_reasons(result.reasons, method_name=method_name)
    policy_id = result.policy_id
    if policy_id is not None and not isinstance(policy_id, str):
        raise TypeError(f"GuardrailProvider.{method_name} returned a non-string policy_id")
    raw_metadata = result.metadata
    if raw_metadata is None:
        metadata: dict[str, Any] = {}
    elif isinstance(raw_metadata, Mapping):
        metadata = dict(raw_metadata)
    else:
        raise TypeError(f"GuardrailProvider.{method_name} returned non-mapping metadata")
    return GuardrailDecision(
        allow=allow,
        reasons=reasons,
        policy_id=policy_id,
        metadata=metadata,
    )


class OAPGuardrailProviderAdapter:
    """Adapt APort's ``OAPGuardrailProvider`` results to ``GuardrailDecision``."""

    def __init__(self, provider: Any) -> None:
        self._provider = provider
        self.name = str(getattr(provider, "name", "aport"))

    @property
    def policy_id(self) -> Any:
        return getattr(self._provider, "policy_id", None)

    @property
    def policy_version(self) -> Any:
        return getattr(self._provider, "policy_version", None)

    @property
    def version(self) -> Any:
        return getattr(self._provider, "version", "unknown")

    def release_policy_parameters(self) -> dict[str, object]:
        release = getattr(self._provider, "release_policy_parameters", None)
        if callable(release):
            declared = release()
            if isinstance(declared, dict):
                return declared
        return {}

    def evaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return convert_oap_result(self._provider.evaluate(request), method_name="evaluate")

    async def aevaluate(self, request: GuardrailRequest) -> GuardrailDecision:
        return convert_oap_result(await self._provider.aevaluate(request), method_name="aevaluate")


def adapt_guardrail_provider(provider: Any, *, provider_use: str | None = None) -> Any:
    """Wrap the documented APort provider in :class:`OAPGuardrailProviderAdapter`."""
    if isinstance(provider, OAPGuardrailProviderAdapter):
        return provider
    if is_aport_oap_provider(provider, provider_use=provider_use):
        return OAPGuardrailProviderAdapter(provider)
    return provider
