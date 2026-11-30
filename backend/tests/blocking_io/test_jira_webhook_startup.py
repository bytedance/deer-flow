"""The operator-installed Jira worker builds HTTPX/TLS off the Gateway loop."""

import ssl
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from deerflow.extensions.gateway import start_services, stop_services
from deerflow.extensions.loader import ExtensionSpec, load_extensions

EXAMPLE = Path(__file__).resolve().parents[3] / "examples/deerflow-extension-jira-summary"


@pytest.fixture
def loaded_jira_extension(monkeypatch):
    # As in create_app(), load package metadata before starting the async lifespan.
    monkeypatch.syspath_prepend(str(EXAMPLE))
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
    extension = ExtensionSpec.model_validate(
        {
            "name": "jira-summary",
            "use": "deerflow_extension_jira_summary:install",
            "config": {"enabled": True},
            "host_access": {"signed_webhooks": ["jira-summary"], "model_invocation": {"roles": {"summary": "synthetic-model"}}},
        }
    )
    loaded, diagnostics = load_extensions([extension])
    assert not diagnostics
    return loaded


@pytest.mark.asyncio
async def test_jira_service_loads_tls_off_loop(monkeypatch, loaded_jira_extension):
    loop_thread = threading.get_ident()
    calls = []
    create_default_context = ssl.create_default_context

    def create_context(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        calls.append("tls")
        return create_default_context(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", create_context)
    assert not await start_services(loaded_jira_extension, SimpleNamespace(), None)
    assert not await stop_services(loaded_jira_extension)
    assert "tls" in calls
