"""Signed webhook contributions; no web framework dependency."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class SignedWebhookResponse:
    status_code: int = 200
    body: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SignedWebhook:
    """Exact POST endpoint under /api/webhooks/extensions/.

    The host bounds and verifies the raw request with HMAC-SHA256 before
    calling the handler. The secret is set by the deployment operator and is
    never available to the request handler through request metadata.
    """

    name: str
    secret: str = field(repr=False)
    handler: Callable[[bytes], Awaitable[SignedWebhookResponse]]
    single_process_only: bool = False


@runtime_checkable
class SignedWebhookRegistry(Protocol):
    """Optional registration capability; the host still checks the operator grant."""

    def signed_webhook(self, webhook: SignedWebhook) -> bool:
        """Return True only when the host accepts this signed webhook registration."""
        return False
