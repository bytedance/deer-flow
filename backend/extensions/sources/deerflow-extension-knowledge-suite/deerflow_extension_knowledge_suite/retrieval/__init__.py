"""Read-only provider within the unified install."""

from deerflow_extension_api import ExtensionRegistry

from .provider import WeKnoraProvider

__all__ = ["WeKnoraProvider", "register"]


def register(registry: ExtensionRegistry, provider: WeKnoraProvider) -> None:
    if not registry.knowledge_provider("weknora", provider):
        raise RuntimeError("This host does not support knowledge provider registration")
