"""Install the Jira Cloud issue-summary webhook and worker."""

from collections.abc import Mapping
from typing import Any

from deerflow_extension_api import ExtensionRegistry, SignedWebhook, SignedWebhookRegistry, extension

from .summary import JiraIssueSummaries, JiraIssueSummaryConfig


@extension(api="0.2.14", name="jira-summary")
def install(registry: ExtensionRegistry, config: Mapping[str, Any]) -> None:
    if config.get("enabled") is not True:
        return
    if not isinstance(registry, SignedWebhookRegistry):
        raise ValueError("Jira summaries require a host with signed webhook support")
    settings = JiraIssueSummaryConfig.from_env()
    if settings is None:
        raise ValueError("Jira summaries are enabled but the required Jira environment is missing or invalid")

    service = JiraIssueSummaries(settings)
    if not registry.signed_webhook(SignedWebhook("jira-summary", settings.webhook_secret, service.receive, single_process_only=True)):
        raise ValueError("Jira summaries require the jira-summary signed_webhooks host grant")
    registry.service(service)
