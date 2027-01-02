"""Compatibility re-export shim for ``deerflow_sandbox_api.download``."""

from deerflow_sandbox_api.download import (
    DEFAULT_DOWNLOAD_LIMIT as DEFAULT_DOWNLOAD_LIMIT,
)
from deerflow_sandbox_api.download import (
    MAX_IMAGE_BYTES as MAX_IMAGE_BYTES,
)
from deerflow_sandbox_api.download import (
    download_limit as download_limit,
)
from deerflow_sandbox_api.download import (
    read_download_stream as read_download_stream,
)

__all__ = [
    "DEFAULT_DOWNLOAD_LIMIT",
    "MAX_IMAGE_BYTES",
    "download_limit",
    "read_download_stream",
]
