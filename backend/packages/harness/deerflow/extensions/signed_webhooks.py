"""Host-owned HTTP authentication for the exact signed webhook contribution."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re

from deerflow_extension_api import SignedWebhook, SignedWebhookResponse
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)
_SIGNATURE = re.compile(r"sha256=[0-9a-fA-F]{64}")
_MAX_BODY_BYTES = 256 * 1024


def signed_webhook_endpoint(webhook: SignedWebhook, source: str):
    secret = webhook.secret.encode("utf-8")

    async def receive(request: Request) -> JSONResponse:
        signature = request.headers.get("X-Hub-Signature", "")
        if _SIGNATURE.fullmatch(signature) is None:
            raise HTTPException(status_code=401, detail="Invalid webhook signature")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Webhook body is too large")
            body.extend(chunk)
        expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature.lower()):
            raise HTTPException(status_code=401, detail="Invalid webhook signature")

        try:
            result = await webhook.handler(bytes(body))
            if not isinstance(result, SignedWebhookResponse) or not 200 <= result.status_code <= 599:
                raise TypeError("Invalid signed webhook response")
            return JSONResponse(result.body, status_code=result.status_code)
        except Exception as exc:
            logger.warning("Signed webhook failed for extension %s (%s)", source, type(exc).__name__)
            raise HTTPException(status_code=503, detail="Webhook handler unavailable") from None

    return receive
