"""Signed webhook entry point for the Jira Cloud issue-summary integration."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response

from app.gateway.deps import multi_process_deployment
from app.gateway.jira_issue_summary import JiraIssueSummaries, JiraIssueSummaryConfig, create_jira_client, parse_jira_event
from deerflow.config.app_config import get_app_config

logger = logging.getLogger(__name__)
_MAX_BODY_BYTES = 256 * 1024
_SIGNATURE = re.compile(r"sha256=[0-9a-fA-F]{64}")


def include_jira_webhook(app: FastAPI) -> None:
    config = JiraIssueSummaryConfig.from_env()
    if config is None:
        return

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if multi_process_deployment(await asyncio.to_thread(get_app_config)):
            logger.warning("Jira issue summaries are disabled in multi-process deployments")
            yield
            return
        # httpx builds its TLS context (and reads the CA bundle) on construction.
        async with await asyncio.to_thread(create_jira_client, config) as client:
            service = JiraIssueSummaries(config, client)
            app.state.jira_issue_summaries = service
            worker = asyncio.create_task(service.run(), name="jira-issue-summaries")
            try:
                yield
            finally:
                app.state.jira_issue_summaries = None
                try:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(service.wait_idle(), timeout=5)
                finally:
                    worker.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker

    router = APIRouter(prefix="/api/webhooks", tags=["webhooks"], lifespan=lifespan)

    @router.post("/jira")
    async def receive(request: Request, response: Response) -> dict[str, bool]:
        signature = request.headers.get("X-Hub-Signature", "")
        if _SIGNATURE.fullmatch(signature) is None:
            raise HTTPException(status_code=401, detail="Invalid Jira webhook signature")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Jira webhook body is too large")
            body.extend(chunk)
        expected = "sha256=" + hmac.new(config.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature.lower()):
            raise HTTPException(status_code=401, detail="Invalid Jira webhook signature")

        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            raise HTTPException(status_code=400, detail="Invalid Jira webhook JSON") from None
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid Jira webhook JSON")
        event = parse_jira_event(payload, config)
        if event is None:
            return {"queued": False}
        service = getattr(request.app.state, "jira_issue_summaries", None)
        if service is None:
            raise HTTPException(status_code=503, detail="Jira issue summary worker unavailable")
        try:
            queued = await service.enqueue(event)
        except asyncio.QueueFull:
            raise HTTPException(status_code=503, detail="Jira issue summary queue is full") from None
        if queued:
            response.status_code = 202
        return {"queued": queued}

    app.include_router(router)
