"""One contract for the allow/deny verdict a provider returns.

``GuardrailDecision`` and ``AuthzDecision`` are plain dataclasses, so their
``allow: bool`` annotation is not enforced at runtime. A provider can return
a verdict whose ``allow`` is the string ``"false"`` or the integer ``1``, and
reading that value as a truth value turns a verdict that expressed no
decision into an allow: the non-empty string and the integer are both truthy.

A verdict whose ``allow`` is not a real ``bool`` carries no decision, so it is
refused rather than interpreted. The plugin authorization path already applies
this rule to the verdict it consumes
(:func:`deerflow.authz.plugin_authz._validated_decision`); the guardrail
middleware and the authorization adapter use the same rule here, so a malformed
verdict fails the same way at every seam: as a provider failure, which each
seam resolves through its own fail-closed / fail-open policy.
"""

from __future__ import annotations

from typing import Any

_MISSING = object()


class MalformedVerdictError(TypeError):
    """A provider returned a verdict whose ``allow`` is not a real ``bool``."""


def require_bool_allow(decision: Any, *, provider: str, method_name: str) -> bool:
    """Return the verdict's ``allow`` as a ``bool``, or raise.

    The verdict must expose an ``allow`` attribute that is exactly a ``bool``.
    The check is on the exact type rather than on truthiness: ``"false"`` and
    ``1`` are both truthy, so only the native ``bool`` is a decision. A truthy
    string, a number, or ``None`` is not a decision, so it is refused rather
    than interpreted.

    The message names the type of the offending value, never the value: a
    provider can return an arbitrarily long string, and echoing it would put
    unbounded content into the log and into the agent-visible error message.

    Args:
        decision: The provider's verdict.
        provider: The provider protocol name, so each seam's message names the
            protocol its own provider implements.
        method_name: The provider method that produced the verdict, for the
            message.

    Raises:
        MalformedVerdictError: The verdict carries no usable allow/deny answer.
    """
    allow = getattr(decision, "allow", _MISSING)
    if allow is _MISSING:
        raise MalformedVerdictError(f"{provider}.{method_name} must return a verdict with a bool allow, but the verdict has no 'allow' attribute")
    if type(allow) is not bool:
        raise MalformedVerdictError(f"{provider}.{method_name} must return a verdict with a bool allow, got allow of type {type(allow).__name__}")
    return allow
