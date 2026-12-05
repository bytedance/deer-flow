"""Shared utility helpers for the Gateway layer."""

import hmac
import re

_LOG_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def sanitize_log_param(value: str) -> str:
    """Strip C0/C1 controls and DEL while preserving printable Unicode."""
    return _LOG_CONTROL_CHARACTERS.sub("", value)


def constant_time_equals(a: str, b: str) -> bool:
    """Compare two secret strings in constant time, never raising on content.

    ``hmac.compare_digest`` raises ``TypeError`` for ``str`` operands holding
    non-ASCII characters, and headers, cookies and query values are client
    controlled, so a stray byte would turn a rejection into a 500. Comparing
    the UTF-8 encodings keeps the same result for ASCII input; ``surrogatepass``
    lets even a lone surrogate encode instead of raising.
    """
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))
