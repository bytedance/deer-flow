"""Browser assets of the independently authorized platform API."""

from pathlib import Path

from deerflow_extension_api import ExtensionRegistry
from deerflow_extension_api.plugins import BrowserAssets, PluginContribution


def register(registry: ExtensionRegistry) -> None:
    if not registry.plugin(
        PluginContribution(
            namespace="knowledge-center",
            title="知识中心 / Knowledge center",
            description="浏览授权空间，导入知识并查询处理状态 / Browse authorized spaces, import knowledge and inspect processing status",
            enabled=True,
            frontend=BrowserAssets("knowledge-center.v1", Path(__file__).parent),
        )
    ):
        raise RuntimeError("Knowledge center requires the full-stack plugin host")
