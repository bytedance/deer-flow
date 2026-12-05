"""Operator-enabled PostgreSQL knowledge platform; no file fallback."""

import os

from deerflow_extension_api import ExtensionRegistry
from deerflow_extension_api.plugins import BackendAction, PluginContribution

from .router import NAMESPACE, build_router
from .service import Platform
from .store import Store, administrator


async def contract(payload, context):
    administrator(context.principal)
    return {"version": 2, "authorization": "space-intersection-with-explicit-postgres-grants", "storage": "postgresql", "retrieval_acl": False}


def register(registry: ExtensionRegistry, *, management_enabled: bool) -> None:
    platform = Platform(Store(os.getenv("KNOWLEDGE_PLATFORM_DATABASE_URL", "")))
    if not registry.plugin(PluginContribution(namespace=NAMESPACE, title="Knowledge platform", enabled=True, backend=(BackendAction("contract", contract),))):
        raise RuntimeError("Host does not support platform plugin admission")
    registry.routers((build_router(platform, management_enabled=management_enabled),))
