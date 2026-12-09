"""Strict file-only credential loading for the private local LLM bridge."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

TOKEN_MIN_BYTES = 32
TOKEN_MAX_BYTES = 512
_TOKEN_RE = re.compile(rb"^[A-Za-z0-9_-]+$")


class LocalGatewayCredentialError(RuntimeError):
    """Raised without exposing credential content or filesystem diagnostics."""


def load_local_gateway_bearer_token(path: str | Path) -> str:
    """Read one root-projected bearer token without following links.

    The caller is responsible for pinning the path to the dedicated container
    credential mount. This helper deliberately has no environment fallback.
    """

    try:
        descriptor = os.open(
            Path(path),
            os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0),
        )
        with os.fdopen(descriptor, "rb") as credential_file:
            metadata = os.fstat(credential_file.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_size > TOKEN_MAX_BYTES + 1
                or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO)
            ):
                raise LocalGatewayCredentialError("local gateway credential unavailable")
            raw = credential_file.read(TOKEN_MAX_BYTES + 2)
    except LocalGatewayCredentialError:
        raise
    except (OSError, TypeError, ValueError) as exc:
        raise LocalGatewayCredentialError("local gateway credential unavailable") from exc

    if raw.endswith(b"\n"):
        raw = raw[:-1]
    if (
        not TOKEN_MIN_BYTES <= len(raw) <= TOKEN_MAX_BYTES
        or _TOKEN_RE.fullmatch(raw) is None
    ):
        raise LocalGatewayCredentialError("local gateway credential unavailable")
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise LocalGatewayCredentialError("local gateway credential unavailable") from exc
