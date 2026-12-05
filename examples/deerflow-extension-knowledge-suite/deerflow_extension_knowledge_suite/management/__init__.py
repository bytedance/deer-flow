"""Management capability namespace. Requests go through the PostgreSQL platform."""

from deerflow_extension_api import ExtensionRegistry
from deerflow_extension_api.plugins import BackendAction, PluginContribution

from .router import NAMESPACE


async def describe_contract(payload, context):
    if not context.principal.is_admin or context.principal.is_internal:
        raise PermissionError("Management requires an administrator")
    return {"version": 2, "authorization": "postgresql-platform-only", "execution": "provider-owned"}


def register(registry: ExtensionRegistry) -> None:
    if not registry.plugin(PluginContribution(namespace=NAMESPACE, title="Knowledge management", enabled=True, backend=(BackendAction("contract", describe_contract),))):
        raise RuntimeError("Host does not support knowledge management plugin admission")
