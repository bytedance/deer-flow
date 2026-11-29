"""Jira webhook startup resolves config and TLS without blocking the Gateway loop."""

import ssl
import threading

import pytest
from fastapi import FastAPI

from app.gateway.routers import jira_webhooks


@pytest.mark.asyncio
async def test_jira_webhook_loads_config_and_tls_off_loop(monkeypatch):
    settings = {
        "SITE": "https://test-workbench.atlassian.net",
        "PROJECT": "DEMO",
        "BOT_ACCOUNT_ID": "example-bot",
        "ALLOWED_ACCOUNT_IDS": "example-user",
        "BOT_EMAIL": "bot@example.test",
        "API_TOKEN": "example-token",
        "WEBHOOK_SECRET": "example-secret",
    }
    for name, value in settings.items():
        monkeypatch.setenv(f"DEER_FLOW_JIRA_{name}", value)
    loop_thread = threading.get_ident()
    calls = []
    create_default_context = ssl.create_default_context

    def load_config():
        assert threading.get_ident() != loop_thread
        calls.append("config")
        return object()

    def create_context(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        calls.append("tls")
        return create_default_context(*args, **kwargs)

    monkeypatch.setattr(jira_webhooks, "get_app_config", load_config)
    monkeypatch.setattr(jira_webhooks, "multi_process_deployment", lambda _config: False)
    monkeypatch.setattr(ssl, "create_default_context", create_context)

    app = FastAPI()
    jira_webhooks.include_jira_webhook(app)
    async with app.router.lifespan_context(app):
        assert app.state.jira_issue_summaries is not None
    assert app.state.jira_issue_summaries is None
    assert calls[0] == "config"
    assert "tls" in calls
