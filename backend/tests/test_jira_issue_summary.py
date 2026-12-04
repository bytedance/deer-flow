"""Behavioral tests for the opt-in Jira Cloud issue-summary webhook."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from deerflow_extension_api import ModelInvocationRequest, ModelInvocationUnavailable, ModelMessage
from fastapi import FastAPI
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import app.gateway.app as gateway
from app.gateway.deps import langgraph_runtime
from deerflow.config.app_config import AppConfig
from deerflow.config.database_config import DatabaseConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.extensions import get_loaded_extensions, set_loaded_extensions
from deerflow.extensions.gateway import start_services, stop_services
from deerflow.extensions.loader import ExtensionSpec

pytestmark = pytest.mark.bundled_extension

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/deerflow-extension-jira-summary"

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
WEBHOOK_PATH = "/api/webhooks/extensions/jira-summary"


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
        "comment": {"id": "20002", "author": {"accountId": author}, "body": _doc(_mention()), **comment_extra},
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
async def test_gateway_rejects_jira_webhook_without_valid_signature(integration_app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway.create_app()), base_url="http://gateway.test") as client:
        for params in ({"json": _event()}, _signed_request(_event(), secret="different-test-secret")):
            response = await client.post(WEBHOOK_PATH, **params)
            assert response.status_code == 401
            assert response.json()["detail"] == "Invalid webhook signature"


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", [None, ""])
async def test_gateway_does_not_mount_jira_webhook_if_a_required_setting_is_unset(integration_app, monkeypatch: pytest.MonkeyPatch, secret):
    if secret is None:
        monkeypatch.delenv("DEER_FLOW_JIRA_WEBHOOK_SECRET")
    else:
        monkeypatch.setenv("DEER_FLOW_JIRA_WEBHOOK_SECRET", secret)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(gateway.create_app()), base_url="http://gateway.test") as client:
        assert (await client.post(WEBHOOK_PATH, **_signed_request(_event()))).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["uninstalled", "plugin-disabled", "feature-disabled", "wrong-webhook-grant"])
async def test_operator_configuration_is_required_to_expose_signed_jira_route(integration_app, mode):
    config = gateway.get_app_config()
    [spec] = config.plugins
    if mode == "uninstalled":
        config.plugins = []
    elif mode == "plugin-disabled":
        config.plugins = [spec.model_copy(update={"enabled": False})]
    elif mode == "feature-disabled":
        config.plugins = [spec.model_copy(update={"config": {"enabled": False}})]
    else:
        grant = spec.host_access.model_copy(update={"signed_webhooks": ("another-webhook",)})
        config.plugins = [spec.model_copy(update={"host_access": grant})]
    app = gateway.create_app()
    assert not app.state.extensions.services
    assert not app.state.extensions.signed_webhooks
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        assert (await client.post(WEBHOOK_PATH, **_signed_request(_event()))).status_code == 404
        assert (await client.post("/api/webhooks/jira", **_signed_request(_event()))).status_code == 404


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
    before_comment_read: Callable[[], Awaitable[None]] | None = None

    async def respond(self, request: httpx.Request) -> httpx.Response:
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
            if self.before_comment_read is not None:
                await self.before_comment_read()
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
def integration_app(jira_env, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FastAPI, _FakeJira, AsyncMock]]:
    previous = get_loaded_extensions()
    monkeypatch.syspath_prepend(str(EXAMPLE))
    from deerflow_extension_jira_summary import summary

    from deerflow.extensions import model_invocation

    jira = _FakeJira()
    summarize = AsyncMock(return_value=AIMessage(content=json.dumps({"summary": "In progress: waiting for the example fixture."})))
    config = SimpleNamespace(
        plugins=[
            ExtensionSpec.model_validate(
                {
                    "name": "jira-summary",
                    "use": "deerflow_extension_jira_summary:install",
                    "config": {"enabled": True},
                    "host_access": {"signed_webhooks": ["jira-summary"], "model_invocation": {"roles": {"summary": "synthetic-model"}}},
                }
            )
        ],
        get_model_config=lambda name: object() if name == "synthetic-model" else None,
    )

    @asynccontextmanager
    async def _isolated_extension_lifespan(app: FastAPI) -> AsyncIterator[None]:
        extensions = app.state.extensions
        assert not await start_services(extensions, config, None, multi_process=gateway.multi_process_deployment(config))
        try:
            yield
        finally:
            assert not await stop_services(extensions)

    monkeypatch.setattr(gateway, "lifespan", _isolated_extension_lifespan)
    monkeypatch.setattr(gateway, "get_app_config", lambda: config)
    monkeypatch.setenv("GATEWAY_WORKERS", "1")
    monkeypatch.delenv("DEER_FLOW_MULTI_INSTANCE", raising=False)
    monkeypatch.setattr(model_invocation, "create_chat_model", lambda name, **kwargs: SimpleNamespace(ainvoke=summarize))
    monkeypatch.setattr(
        summary,
        "create_jira_client",
        lambda config: httpx.AsyncClient(base_url=config.site, auth=(config.bot_email, config.api_token), transport=httpx.MockTransport(jira.respond)),
    )
    try:
        yield gateway.create_app(), jira, summarize
    finally:
        set_loaded_extensions(previous)


async def _wait_for_jira_worker(app):
    ((_, service),) = app.state.extensions.services
    await service.service.wait_idle()


@pytest.mark.asyncio
async def test_signed_bot_mention_posts_one_summary_to_same_issue_even_on_redelivery(integration_app):
    app, jira, summarize = integration_app
    request = _signed_request(_event(body="Please summarize, [~accountid:example-bot]."))
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        first = await client.post(WEBHOOK_PATH, **request)
        duplicate = await client.post(WEBHOOK_PATH, **request)
        await _wait_for_jira_worker(app)

    assert (first.status_code, first.json()) == (202, {"queued": True})
    assert (duplicate.status_code, duplicate.json()) == (200, {"queued": False})
    assert jira.requests == [("GET", ISSUE_PATH), ("GET", COMMENT_PATH), ("POST", ISSUE_PATH + "/comment")]
    summarize.assert_awaited_once()
    system, user = summarize.await_args.args[0][1:3]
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
@pytest.mark.parametrize("outcome", ["drains", "times-out", "cancelled", "runtime-error"])
async def test_gateway_shutdown_fences_jira_and_drains_already_admitted_work(integration_app, monkeypatch, tmp_path, outcome):
    app, jira, summarize = integration_app
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.delenv("DEER_FLOW_CREDENTIALS_KEY", raising=False)
    config = AppConfig(
        database=DatabaseConfig(backend="memory"),
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        models=[ModelConfig(name="synthetic-model", model="fake", use="langchain_core.language_models.fake_chat_models:FakeListChatModel")],
    )
    if outcome == "times-out":
        monkeypatch.setattr("app.gateway.deps._RUN_DRAIN_TIMEOUT_SECONDS", 0)
    ((_, adapter),) = app.state.extensions.services
    runtime_started, shutdown_requested = asyncio.Event(), asyncio.Event()
    run_drain_started, release_run_drain = asyncio.Event(), asyncio.Event()
    hold_runs = outcome in ("drains", "cancelled")
    comment_started, release_comment = asyncio.Event(), asyncio.Event()
    drain_started, drain_cancelled, comment_cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_comment_read():
        comment_started.set()
        try:
            await release_comment.wait()
        except asyncio.CancelledError:
            comment_cancelled.set()
            raise

    wait_idle = adapter.service.wait_idle

    async def observe_drain():
        drain_started.set()
        try:
            await wait_idle()
        except asyncio.CancelledError:
            drain_cancelled.set()
            raise

    jira.before_comment_read = hold_comment_read
    monkeypatch.setattr(adapter.service, "wait_idle", observe_drain)

    async def run_gateway_runtime():
        # This is the real app-scoped startup/teardown, not the lightweight
        # lifespan used by the other webhook tests.
        async with langgraph_runtime(app, config):
            runtime_started.set()
            await shutdown_requested.wait()
            if outcome == "runtime-error":
                raise RuntimeError("synthetic Gateway failure")

    runtime = asyncio.create_task(run_gateway_runtime())
    expected_error = RuntimeError if outcome == "runtime-error" else asyncio.CancelledError if outcome == "cancelled" else None
    requested_shutdown = False
    try:
        await asyncio.wait_for(runtime_started.wait(), timeout=5)
        if hold_runs:
            # Exercise Jira's grace and cancellation while the run drain is pending.
            shutdown_runs = app.state.run_manager.shutdown

            async def hold_run_drain(*, timeout: float) -> None:
                run_drain_started.set()
                await release_run_drain.wait()
                await shutdown_runs(timeout=timeout)

            monkeypatch.setattr(app.state.run_manager, "shutdown", hold_run_drain)
        invoker = adapter.invoker
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
            assert (await client.post(WEBHOOK_PATH, **_signed_request(_event()))).status_code == 202
            await asyncio.wait_for(comment_started.wait(), timeout=2)
            requested_shutdown = True
            shutdown_requested.set()
            if outcome == "runtime-error":
                await asyncio.wait_for(comment_cancelled.wait(), timeout=2)
                assert not drain_started.is_set()
            else:
                if hold_runs:
                    await asyncio.wait_for(run_drain_started.wait(), timeout=2)
                await asyncio.wait_for(drain_started.wait(), timeout=2)
            another = _event()
            another["comment"]["id"] = "20003"
            assert (await client.post(WEBHOOK_PATH, **_signed_request(another))).status_code == 503
            if outcome == "drains":
                release_comment.set()
            else:
                if outcome == "cancelled":
                    runtime.cancel()
                    await asyncio.wait_for(drain_cancelled.wait(), timeout=2)
                    assert adapter.invoker is None
                    assert not comment_cancelled.is_set()
                    release_run_drain.set()
                await asyncio.wait_for(comment_cancelled.wait(), timeout=2)
    finally:
        release_run_drain.set()
        release_comment.set()
        shutdown_requested.set()
        if expected_error is not None and requested_shutdown:
            with pytest.raises(expected_error):
                await asyncio.wait_for(runtime, timeout=8)
        else:
            await asyncio.wait_for(runtime, timeout=8)

    with pytest.raises(ModelInvocationUnavailable):
        await invoker.invoke(ModelInvocationRequest(messages=[ModelMessage("user", "This call must not reach the model")], model_role="summary"))
    if outcome == "drains":
        assert jira.requests == [("GET", ISSUE_PATH), ("GET", COMMENT_PATH), ("POST", ISSUE_PATH + "/comment")]
        summarize.assert_awaited_once()
        assert len(jira.posts) == 1
    else:
        assert jira.requests == [("GET", ISSUE_PATH), ("GET", COMMENT_PATH)]
        summarize.assert_not_awaited()
        assert jira.posts == []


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
        await _wait_for_jira_worker(app)
    assert (response.status_code, response.json()) == (200, {"queued": False})
    assert jira.requests == []
    summarize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("original_body", ["Thanks", "Thanks [~accountid:example-bot-other]", None], ids=["ordinary", "different-account", "missing-body"])
async def test_jira_comment_created_ignores_a_mention_added_after_creation(integration_app, original_body):
    app, jira, summarize = integration_app
    # Jira already has the edited comment when the original delivery arrives.
    jira.comment_body = _doc({"type": "text", "text": "Thanks "}, _mention())
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(_event(body=original_body)))
        await _wait_for_jira_worker(app)

    assert (response.status_code, response.json()) == (200, {"queued": False})
    assert jira.requests == []
    summarize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "expected_paths"),
    [
        ({"comment_body": _doc({"type": "text", "text": "[~accountid:example-bot]"})}, [ISSUE_PATH, COMMENT_PATH]),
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
        response = await client.post(WEBHOOK_PATH, **_signed_request(_event(body="[~accountid:example-bot]")))
        await _wait_for_jira_worker(app)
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
        await _wait_for_jira_worker(app)
        retry = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
        await _wait_for_jira_worker(app)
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
    monkeypatch.setenv("GATEWAY_WORKERS", "2")
    _, jira, summarize = integration_app
    app = gateway.create_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
    assert response.status_code == 404
    assert jira.requests == []
    summarize.assert_not_awaited()


@pytest.mark.asyncio
async def test_queue_full_does_not_claim_a_delivery_it_did_not_accept(integration_app):
    app, jira, summarize = integration_app
    model_started, finish_model = asyncio.Event(), asyncio.Event()

    async def _slow_model(*_args, **_kwargs):
        model_started.set()
        await finish_model.wait()
        return AIMessage(content='{"summary": "Example summary"}')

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
        await _wait_for_jira_worker(app)
        assert (await client.post(WEBHOOK_PATH, **_signed_request(overflow))).status_code == 202
        await _wait_for_jira_worker(app)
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
        await _wait_for_jira_worker(app)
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
        (
            _doc(
                {"type": "text", "text": "Owner: "},
                {"type": "mention", "attrs": {"id": "ada-id", "text": "@Ada"}},
                {"type": "text", "text": ". Blocked by "},
                {"type": "inlineCard", "attrs": {"url": "https://jira.example.test/browse/DEMO-12"}},
            ),
            "Owner: @Ada. Blocked by https://jira.example.test/browse/DEMO-12",
        ),
        (
            _doc(
                {"type": "text", "text": "Blocked by "},
                {"type": "inlineCard", "attrs": {"data": {"@context": "https://schema.org", "url": "https://jira.example.test/browse/DEMO-12"}}},
                {"type": "inlineCard", "attrs": {"data": "invalid"}},
                {"type": "inlineCard", "attrs": {"data": {"url": 42}}},
            ),
            "Blocked by https://jira.example.test/browse/DEMO-12",
        ),
        (
            _doc(
                {"type": "text", "text": "x" * 5995},
                {"type": "inlineCard", "attrs": {"data": {"url": "https://jira.example.test/browse/DEMO-12"}}},
                {"type": "text", "text": "continued"},
            ),
            "x" * 5995 + "https",
        ),
        (
            _doc(
                {"type": "text", "text": "Cutover date: "},
                {"type": "date", "attrs": {"timestamp": "1767225600000"}},
                {"type": "date", "attrs": {"timestamp": "not-a-timestamp"}},
                {"type": "date", "attrs": {"timestamp": "999999999999999"}},
                {"type": "text", "text": "."},
            ),
            "Cutover date: 2026-01-01.",
        ),
        (
            _doc({"type": "text", "text": "x" * 5992}, {"type": "date", "attrs": {"timestamp": "1767225600000"}}),
            "x" * 5992 + "2026-01-",
        ),
    ],
    ids=[
        "inline-and-block-separators",
        "length-budget",
        "inline-status-label",
        "status-label-length-budget",
        "mention-and-inline-card",
        "json-ld-inline-card",
        "json-ld-inline-card-length-budget",
        "inline-date",
        "date-length-budget",
    ],
)
async def test_adf_description_keeps_inline_text_and_breaks_within_budget(integration_app, description, expected):
    app, jira, summarize = integration_app
    jira.description = description
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway.test") as client:
        response = await client.post(WEBHOOK_PATH, **_signed_request(_event()))
        await _wait_for_jira_worker(app)
    assert response.status_code == 202
    summarize.assert_awaited_once()
    user = summarize.await_args.args[0][2]
    assert json.loads(user.content)["description"] == expected
    assert jira.requests == [("GET", ISSUE_PATH), ("GET", COMMENT_PATH), ("POST", ISSUE_PATH + "/comment")]
