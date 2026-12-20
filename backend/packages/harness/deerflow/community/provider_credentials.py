"""Compatibility shim: the credential rules moved to ``deerflow.utils.provider_credentials``.

Sandbox providers share these rules with the search and fetch tools, so the
single owner lives in the neutral ``deerflow.utils`` module. This path stays a
pure re-export for existing importers; it must not restate any rule, constant
literal or helper (``tests/test_provider_credentials_single_owner.py`` gates
that).
"""

from deerflow.utils.provider_credentials import (
    ENV_TEMPLATE_PLACEHOLDERS,
    REDACTION_MARKER,
    URL_USERINFO_ERROR,
    is_template_placeholder,
    redact_secret,
    reject_url_userinfo,
    resolve_api_key,
)

__all__ = [
    "ENV_TEMPLATE_PLACEHOLDERS",
    "REDACTION_MARKER",
    "URL_USERINFO_ERROR",
    "is_template_placeholder",
    "redact_secret",
    "reject_url_userinfo",
    "resolve_api_key",
]
