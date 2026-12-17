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

Each entry also carries what the runtime needs to honour its own limits, and a
sanitized identity for the assembly release policy (provider, model and a hash
of the profile's provider settings, never a credential value).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from deerflow.authz.principal import build_principal_from_context
from deerflow.authz.provider import AuthzDecision, AuthzRequest
from deerflow.authz.runtime import resolve_authorization_provider
from deerflow.config.app_config import AppConfig
from deerflow.models.factory import _MODEL_METADATA_FIELDS, create_chat_model

logger = logging.getLogger(__name__)

# Credential-shaped profile fields, as suffixes. Deliberately not the sandbox
# ``*TOKEN*`` glob: it also matches ``max_tokens`` and ``max_completion_tokens``,
# which are behaviour-affecting settings and belong in the policy hash.
_CREDENTIAL_FIELD_SUFFIXES = ("_key", "_secret", "_password", "_token", "_credential", "_credentials")
_CREDENTIAL_FIELD_NAMES = frozenset({"apikey", "secret", "password", "credential", "credentials", "dsn"})


@dataclass(frozen=True)
class ModelFallback:
    """One usable fallback entry: its configured name and a built model.

    ``context_window``, ``output_cap`` and ``supports_vision`` are copied from
    the entry's profile so a switch can apply the fallback's own limits and
    content capabilities instead of inheriting the primary's. ``policy`` is the
    JSON-safe identity exported through the middleware's release policy.
    """

    name: str
    model: Any
    context_window: int | None = None
    output_cap: int | None = None
    supports_vision: bool | None = None
    # Excluded from hashing: a dict is unhashable, and entries are never set
    # members. Comparison still includes it so two entries stay distinguishable.
    policy: Mapping[str, Any] = field(default_factory=dict, hash=False)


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


def _is_credential_field_name(name: str) -> bool:
    lowered = name.strip().casefold()
    if lowered in _CREDENTIAL_FIELD_NAMES:
        return True
    return lowered.endswith(_CREDENTIAL_FIELD_SUFFIXES)


def _fallback_policy(config: Any) -> Mapping[str, Any]:
    """Return the fallback's release-policy identity, without credential values.

    Provider and model are readable; every other provider setting is reduced to
    one canonical hash, so changing a backup's endpoint, sampling or timeout
    changes the assembly fingerprint that an observer compares, while a
    credential rotation does not.
    """
    provider = getattr(config, "use", None)
    model = getattr(config, "model", None)
    try:
        dumped = config.model_dump(mode="json")
    except Exception:
        logger.debug("Could not dump fallback model config for the release policy", exc_info=True)
        dumped = None
    settings_hash: str | None = None
    if isinstance(dumped, Mapping):
        settings = {key: value for key, value in dumped.items() if key not in _MODEL_METADATA_FIELDS and not _is_credential_field_name(str(key))}
        try:
            from deerflow_extension_api import canonical_hash

            settings_hash = canonical_hash(settings)
        except Exception:
            logger.debug("Could not hash fallback model settings for the release policy", exc_info=True)
    return {"provider": provider, "model": model, "settings_hash": settings_hash}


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
        config = app_config.get_model_config(name)
        if config is None:
            continue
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
        window = getattr(config, "context_window", None)
        output_cap = getattr(config, "max_tokens", None)
        vision = getattr(config, "supports_vision", None)
        fallbacks.append(
            ModelFallback(
                name=name,
                model=model,
                context_window=window if isinstance(window, int) and window > 0 else None,
                output_cap=output_cap if isinstance(output_cap, int) and output_cap > 0 else None,
                supports_vision=vision if isinstance(vision, bool) else None,
                policy=_fallback_policy(config),
            )
        )

    if fallbacks:
        logger.info(
            "Model '%s' has fallback chain: %s",
            model_name,
            ", ".join(fallback.name for fallback in fallbacks),
        )
    return tuple(fallbacks)
