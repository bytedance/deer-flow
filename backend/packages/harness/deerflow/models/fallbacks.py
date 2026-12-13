"""Resolve and build the model-fallback chain declared on a model profile.

A profile's ``fallbacks`` list is an ordered availability policy: when the
primary provider stays unavailable past the retry budget (or its circuit
breaker opens), the run may continue on the next entry. This module owns the
assembly-time half — which names are usable for this caller, and a model
instance for each — so the runtime error path only has to swap a request.

The chain is deliberately flat and one-level: entries are tried in declared
order, an entry is never expanded into *its* fallbacks, and a name resolves to
at most one model. That keeps the policy operator-legible and bounds worst-case
failover latency by the list length.

Fallbacks are a provider-level availability measure, not a quality ranking:

* The fallback inherits the run's resolved thinking and reasoning-effort
  request (its own contract normalizes what it cannot honor).
* The primary profile's per-agent sampling overrides are **not** applied: they
  were authored for the primary model and may be invalid on another provider.
* Authorization is re-checked per name with the same ``model:use`` contract the
  primary passed. An unauthorized entry is skipped, never used as a bypass.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from deerflow.authz.principal import build_principal_from_context
from deerflow.authz.provider import AuthzDecision, AuthzRequest
from deerflow.authz.runtime import resolve_authorization_provider
from deerflow.config.app_config import AppConfig
from deerflow.models.factory import create_chat_model

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelFallback:
    """One usable fallback entry: its configured name and a built model."""

    name: str
    model: Any


def _authorized_fallback_names(
    names: Sequence[str],
    *,
    app_config: AppConfig,
    context: Mapping[str, Any] | None,
    authorization_provider: Any,
) -> list[str]:
    """Filter ``names`` through the caller's action-scoped ``model:use`` policy.

    Mirrors the primary model's ``_authorize_model_name`` decision so a fallback
    can never reach a model the caller could not have selected directly. A
    provider error skips the entry (fail closed for that entry) instead of
    falling back to an unverified model.
    """
    authz_config = app_config.authorization
    if authz_config.enabled is not True:
        return list(names)

    provider = authorization_provider
    if provider is None:
        provider = resolve_authorization_provider(authz_config)
    if provider is None:
        logger.warning("Model fallbacks disabled: authorization is enabled but no provider could be resolved.")
        return []

    principal = build_principal_from_context(context or {}, default_role=authz_config.default_role)
    allowed: list[str] = []
    for name in names:
        try:
            decision = provider.authorize(AuthzRequest(principal=principal, resource="model", action="use", target=name))
            if not isinstance(decision, AuthzDecision):
                raise TypeError("AuthorizationProvider.authorize must return AuthzDecision")
            if decision.allow:
                allowed.append(name)
            else:
                logger.warning("Fallback model '%s' is not authorized for the current role; skipping.", name)
        except Exception:
            logger.warning(
                "Authorization provider failed while checking fallback model '%s'; skipping.",
                name,
                exc_info=True,
            )
    return allowed


def resolve_model_fallbacks(
    model_name: str,
    *,
    app_config: AppConfig,
    context: Mapping[str, Any] | None = None,
    authorization_provider: Any = None,
    thinking_enabled: bool = False,
    reasoning_effort: str | None = None,
) -> tuple[ModelFallback, ...]:
    """Return the usable fallback chain for ``model_name``, in declared order.

    Unknown names, the model itself and duplicates are skipped with a warning
    (the config validator already rejects the latter two, but a reloaded or
    hand-built config can still reach here). A model that cannot be constructed
    for this run — for example a reasoning request its contract rejects — is
    skipped rather than failing the whole run at assembly.
    """
    primary = app_config.get_model_config(model_name)
    if primary is None or not primary.fallbacks:
        return ()

    candidates: list[str] = []
    seen = {model_name}
    for raw_name in primary.fallbacks:
        name = raw_name.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        if app_config.get_model_config(name) is None:
            logger.warning("Model '%s' lists unknown fallback '%s'; skipping it.", model_name, name)
            continue
        candidates.append(name)
    if not candidates:
        return ()

    candidates = _authorized_fallback_names(
        candidates,
        app_config=app_config,
        context=context,
        authorization_provider=authorization_provider,
    )

    fallbacks: list[ModelFallback] = []
    for name in candidates:
        try:
            model = create_chat_model(
                name=name,
                thinking_enabled=thinking_enabled,
                reasoning_effort=reasoning_effort,
                app_config=app_config,
                attach_tracing=False,
            )
        except Exception:
            logger.warning(
                "Could not build fallback model '%s' for primary '%s'; skipping it.",
                name,
                model_name,
                exc_info=True,
            )
            continue
        fallbacks.append(ModelFallback(name=name, model=model))

    if fallbacks:
        logger.info(
            "Model '%s' has fallback chain: %s",
            model_name,
            ", ".join(fallback.name for fallback in fallbacks),
        )
    return tuple(fallbacks)
