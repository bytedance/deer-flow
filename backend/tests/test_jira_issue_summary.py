"""Behavioral tests for the opt-in Jira Cloud issue-summary webhook."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import app.gateway.app as gateway

JIRA_ENV = {
    "DEER_FLOW_JIRA_SITE": "https://test-workbench.atlassian.net",
    "DEER_FLOW_JIRA_PROJECT": "DEMO",
    "DEER_FLOW_JIRA_BOT_ACCOUNT_ID": "example-bot",
    "DEER_FLOW_JIRA_ALLOWED_ACCOUNT_IDS": "example-user",
    "DEER_FLOW_JIRA_BOT_EMAIL": "bot@example.test",
    "DEER_FLOW_JIRA_API_TOKEN": "example-token",
    "DEER_FLOW_JIRA_WEBHOOK_SECRET": "example-secret",
}
ISSUE_PATH = "/rest/api/3/issue/10001"
PROJECT_PATH = "/rest/api/3/project/30003"
COMMENT_PATH = ISSUE_PATH + "/comment/20002"
WEBHOOK_PATH = "/api/webhooks/jira"


def _doc(*nodes: dict) -> dict:
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": list(nodes)}]}


def _mention(account_id: str = "example-bot") -> dict:
    return {"type": "mention", "attrs": {"id": account_id, "text": "@DeerFlow"}}


def _event(
    *,
    kind: str = "comment_created",
    project: str = "DEMO",
    author: str = "example-user",
    **comment_extra,
) -> dict:
    return {
        "webhookEvent": kind,
        "issue": {"id": "10001", "fields": {"project": {"key": project}}},
        "comment": {"id": "20002", "author": {"accountId": author}, **comment_extra},
    }


def _signed_request(event: dict, *, secret: str = JIRA_ENV["DEER_FLOW_JIRA_WEBHOOK_SECRET"]) -> dict:
    body = json.dumps(event).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"content": body, "headers": {"X-Hub-Signature": f"sha256={signature}"}}


@pytest.fixture
def jira_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in JIRA_ENV.items():
        monkeypatch.setenv(key, value)


@pytest.mark.asyncio
async def test_gateway_rejects_jira_webhook_without_valid_signature(jira_env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway.create_app()), base_url="http://gateway.test") as client:
        for params in ({"json": _event()}, _signed_request(_event(), secret="different-test-secret")):
            response = await client.post(WEBHOOK_PATH, **params)
            assert response.status_code == 401
            assert response.json()["detail"] == "Invalid Jira webhook signature"


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", [None, ""])
async def test_gateway_does_not_mount_jira_webhook_if_a_required_setting_is_unset(jira_env, monkeypatch: pytest.MonkeyPatch, secret):
    if secret is None:
        monkeypatch.delenv("DEER_FLOW_JIRA_WEBHOOK_SECRET")
    else:
        monkeypatch.setenv("DEER_FLOW_JIRA_WEBHOOK_SECRET", secret)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway.create_app()), base_url="http://gateway.test") as client:
        assert (await client.post(WEBHOOK_PATH, **_signed_request(_event()))).status_code == 404


@dataclass
class _FakeJira:
    requests: list[tuple[str, str]] = field(default_factory=list)
    posts: list[dict] = field(default_factory=list)
    public_issue: bool = True
    canonical_project: str = "DEMO"
    canonical_project_type: str | None = "software"
    canonical_project_id: str | None = "30003"
    omit_project_type: bool = False
    project_details: dict = field(default_factory=lambda: {"id": "30003", "key": "DEMO", "projectTypeKey": "business"})
    description: dict = field(default_factory=lambda: _doc({"type": "text", "text": "The example fixture has been requested."}))
    comment_body: dict = field(default_factory=lambda: _doc(_mention()))
    canonical_visibility: dict | None = None
    post_times_out: bool = False

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        assert request.url.host == "test-workbench.atlassian.net"
        assert request.headers.get("authorization", "").startswith("Basic ")
        if request.method == "GET" and request.url.path == ISSUE_PATH:
            assert set(request.url.params["fields"].split(",")) == {"project", "security", "summary", "status", "description"}
            project = {"key": self.canonical_project, "id": self.canonical_project_id}
            if not self.omit_project_type:
                project["projectTypeKey"] = self.canonical_project_type
            return httpx.Response(
                200,
                json={
                    "id": "10001",
                    "fields": {
                        "project": project,
                        "security": None if self.public_issue else {"id": "restricted"},
                        "summary": "Replace the missing test fixture",
                        "status": {"name": "In progress"},
                        "description": self.description,
                    },
                },
            )
        if request.method == "GET" and request.url.path == PROJECT_PATH:
            return httpx.Response(200, json=self.project_details)
        if request.method == "GET" and request.url.path == COMMENT_PATH:
            return httpx.Response(
                200,
                json={
                    "id": "20002",
                    "author": {"accountId": "example-user"},
                    "visibility": self.canonical_visibility,
                    "body": self.comment_body,
                },
            )
        if request.method == "POST" and request.url.path == ISSUE_PATH + "/comment":
            self.posts.append(json.loads(request.content))
            if self.post_times_out:
                raise httpx.ReadTimeout("synthetic comment POST timeout")
            return httpx.Response(201)
        pytest.fail(f"Unexpected Jira request: {request.method} {request.url.path}")


@pytest.fixture
def integration_app(jira_env, monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, _FakeJira, AsyncMock]:
    from app.gateway import jira_issue_summary
    from app.gateway.routers import jira_webhooks
    from deerflow.utils import oneshot_llm

    jira = _FakeJira()
    summarize = AsyncMock(return_value=AIMessage(content="<think>private reasoning</think>In progress: waiting for the example fixture."))

    @asynccontextmanager
    async def _ignore_unrelated_gateway_services(_app: FastAPI) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(gateway, "lifespan", _ignore_unrelated_gateway_services)
    monkeypatch.setattr(jira_webhooks, "multi_process_deployment", lambda _config: False)
    monkeypatch.setattr(jira_webhooks, "get_app_config", object)
    monkeypatch.setattr(jira_issue_summary, "get_app_config", object)
    monkeypatch.setattr(oneshot_llm, "create_chat_model", lambda **kwargs: SimpleNamespace(ainvoke=summarize))
    monkeypatch.setattr(oneshot_llm, "inject_langfuse_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        jira_webhooks,
        "create_jira_client",
        lambda config: httpx.AsyncClient(base_url=config.site, auth=(config.bot_email, config.api_token), transport=httpx.MockTransport(jira.respond)),
    )
    return gateway.create_app(), jira, summarize


@pytest.mark.asyncio
async def test_signed_bot_mention_posts_one_summary_to_same_issue_even_on_redelivery(integration_app):
    app, jira, summarize = integration_app
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        first = await client.post(WEBHOOK_PATH, **_signed_request(_event(body="legacy Jira webhook body")))
        duplicate = await client.post(WEBHOOK_PATH, **_signed_request(_event(body="legacy Jira webhook body")))
        await app.state.jira_issue_summaries.wait_idle()

    assert (first.status_code, first.json()) == (202, {"queued": True})
    assert (duplicate.status_code, duplicate.json()) == (200, {"queued": False})
    assert jira.requests == [("GET", ISSUE_PATH), ("GET", COMMENT_PATH), ("POST", ISSUE_PATH + "/comment")]
    summarize.assert_awaited_once()
    system, user = summarize.await_args.args[0]
    assert isinstance(system, SystemMessage) and "example fixture" not in system.content
    assert isinstance(user, HumanMessage)
    assert json.loads(user.content) == {
        "title": "Replace the missing test fixture",
        "status": "In progress",
        "description": "The example fixture has been requested.",
    }
    assert jira.posts == [
        {
            "body": {
                "type": "doc",
                "version": 1,
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "AI-generated issue summary"}]},
                    {"type": "paragraph", "content": [{"type": "text", "text": "In progress: waiting for the example fixture."}]},
                ],
            }
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        _event(kind="comment_updated"),
        _event(author="example-bot"),
        _event(author="not-in-allowlist"),
        _event(project="OUTSIDE"),
        _event(jsdPublic=False),
        _event(body=_doc({"type": "text", "text": "@DeerFlow"})),
        _event(visibility={"type": "role", "value": "Admins"}),
    ],
)
async def test_unsupported_or_restricted_webhooks_never_contact_jira(integration_app, event):
    app, jira, summarize = integration_app
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(event))
        await app.state.jira_issue_summaries.wait_idle()
    assert (response.status_code, response.json()) == (200, {"queued": False})
    assert jira.requests == []
    summarize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "expected_paths"),
    [
        ({"comment_body": _doc({"type": "text", "text": "@DeerFlow"})}, [ISSUE_PATH, COMMENT_PATH]),
        ({"comment_body": _doc(_mention("someone-else"))}, [ISSUE_PATH, COMMENT_PATH]),
        ({"canonical_visibility": {"type": "role", "value": "Admins"}}, [ISSUE_PATH, COMMENT_PATH]),
        ({"public_issue": False}, [ISSUE_PATH]),
        ({"canonical_project": "OUTSIDE"}, [ISSUE_PATH]),
        ({"canonical_project_type": "service_desk"}, [ISSUE_PATH]),
        ({"canonical_project_type": None}, [ISSUE_PATH]),
        ({"omit_project_type": True, "public_issue": False}, [ISSUE_PATH]),
        ({"omit_project_type": True, "canonical_project": "OUTSIDE"}, [ISSUE_PATH]),
        ({"omit_project_type": True, "canonical_project_id": None}, [ISSUE_PATH]),
        ({"omit_project_type": True, "canonical_project_id": "not-an-id"}, [ISSUE_PATH]),
        ({"omit_project_type": True, "project_details": {"id": "wrong-id", "key": "DEMO", "projectTypeKey": "business"}}, [ISSUE_PATH, PROJECT_PATH]),
        ({"omit_project_type": True, "project_details": {"id": "30003", "key": "OUTSIDE", "projectTypeKey": "business"}}, [ISSUE_PATH, PROJECT_PATH]),
        ({"omit_project_type": True, "project_details": {"id": "30003", "key": "DEMO", "projectTypeKey": "service_desk"}}, [ISSUE_PATH, PROJECT_PATH]),
        ({"omit_project_type": True, "project_details": {"id": "30003", "key": "DEMO"}}, [ISSUE_PATH, PROJECT_PATH]),
    ],
)
async def test_canonical_jira_scope_and_typed_mention_are_required(integration_app, settings, expected_paths):
    app, jira, summarize = integration_app
    for name, value in settings.items():
        setattr(jira, name, value)
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
        await app.state.jira_issue_summaries.wait_idle()
    assert response.status_code == 202
    assert jira.requests == [("GET", path) for path in expected_paths]
    assert jira.posts == []
    summarize.assert_not_awaited()


@pytest.mark.asyncio
async def test_ambiguous_jira_reply_does_not_trigger_duplicate_post(integration_app):
    app, jira, summarize = integration_app
    jira.post_times_out = True
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        first = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
        await app.state.jira_issue_summaries.wait_idle()
        retry = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
        await app.state.jira_issue_summaries.wait_idle()
    assert first.status_code == 202
    assert (retry.status_code, retry.json()) == (200, {"queued": False})
    summarize.assert_awaited_once()
    assert len(jira.posts) == 1


@pytest.mark.asyncio
async def test_jira_hook_rejects_oversize_before_dispatch(integration_app):
    app, jira, summarize = integration_app
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(_event(body="x" * (256 * 1024 + 1))))
    assert response.status_code == 413
    assert jira.requests == []
    summarize.assert_not_awaited()


@pytest.mark.asyncio
async def test_jira_worker_is_not_started_in_multi_gateway_deployment(integration_app, monkeypatch: pytest.MonkeyPatch):
    from app.gateway.routers import jira_webhooks

    monkeypatch.setattr(jira_webhooks, "multi_process_deployment", lambda _config: True)
    app, jira, summarize = integration_app
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
    assert response.status_code == 503
    assert jira.requests == []
    summarize.assert_not_awaited()


@pytest.mark.asyncio
async def test_queue_full_does_not_claim_a_delivery_it_did_not_accept(integration_app):
    app, jira, summarize = integration_app
    model_started, finish_model = asyncio.Event(), asyncio.Event()

    async def _slow_model(*_args, **_kwargs):
        model_started.set()
        await finish_model.wait()
        return AIMessage(content="Example summary")

    summarize.side_effect = _slow_model
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        first = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
        assert first.status_code == 202
        await asyncio.wait_for(model_started.wait(), timeout=2)
        try:
            for n in range(30000, 30016):
                event = _event()
                event["comment"]["id"] = str(n)
                assert (await client.post(WEBHOOK_PATH, **_signed_request(event))).status_code == 202
            overflow = _event()
            overflow["comment"]["id"] = "30016"
            assert (await client.post(WEBHOOK_PATH, **_signed_request(overflow))).status_code == 503
        finally:
            # Pending events skip the fetch of any of their comments.
            jira.canonical_project = "SKIP"
            finish_model.set()
        await app.state.jira_issue_summaries.wait_idle()
        assert (await client.post(WEBHOOK_PATH, **_signed_request(overflow))).status_code == 202
        await app.state.jira_issue_summaries.wait_idle()
    summarize.assert_awaited_once()
    assert len(jira.posts) == 1


@pytest.mark.asyncio
async def test_project_type_fallback_uses_id_from_canonical_issue_and_summarizes_mention(integration_app):
    app, jira, summarize = integration_app
    jira.omit_project_type = True
    event = _event()
    event["issue"]["fields"]["project"]["id"] = "90009"
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(event))
        await app.state.jira_issue_summaries.wait_idle()
    assert response.status_code == 202
    assert jira.requests == [("GET", ISSUE_PATH), ("GET", PROJECT_PATH), ("GET", COMMENT_PATH), ("POST", ISSUE_PATH + "/comment")]
    summarize.assert_awaited_once()
    assert len(jira.posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("description", "expected"),
    [
        (
            {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": "Roll back to "},
                            {"type": "text", "text": "v2.", "marks": [{"type": "strong"}]},
                            {"type": "text", "text": "1 today."},
                            {"type": "hardBreak"},
                            {"type": "text", "text": "Use "},
                            {"type": "text", "text": "release", "marks": [{"type": "code"}]},
                            {"type": "text", "text": ".json."},
                        ],
                    },
                    {"type": "paragraph", "content": [{"type": "text", "text": "See DEMO-12."}]},
                ],
            },
            "Roll back to v2.1 today.\nUse release.json.\nSee DEMO-12.",
        ),
        (
            _doc({"type": "text", "text": "x" * 5998}, {"type": "hardBreak"}, {"type": "text", "text": "yz"}),
            "x" * 5998 + "\ny",
        ),
        (
            _doc(
                {"type": "text", "text": "Deployment decision: "},
                {"type": "status", "attrs": {"text": "Blocked", "color": "red"}},
                {"type": "status", "attrs": {"text": 42}},
                {"type": "text", "text": " until QA signs off."},
            ),
            "Deployment decision: Blocked until QA signs off.",
        ),
        (
            _doc(
                {"type": "text", "text": "x" * 5998},
                {"type": "status", "attrs": {"text": "Blocked", "color": "red"}},
                {"type": "text", "text": "continued"},
            ),
            "x" * 5998 + "Bl",
        ),
    ],
    ids=["inline-and-block-separators", "length-budget", "inline-status-label", "status-label-length-budget"],
)
async def test_adf_description_keeps_inline_text_and_breaks_within_budget(integration_app, description, expected):
    app, jira, summarize = integration_app
    jira.description = description
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
        await app.state.jira_issue_summaries.wait_idle()
    assert response.status_code == 202
    summarize.assert_awaited_once()
    _, user = summarize.await_args.args[0]
    assert json.loads(user.content)["description"] == expected
