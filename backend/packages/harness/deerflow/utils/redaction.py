"""Secret redaction for logging — defense-in-depth against leaking API keys/tokens
into log lines, tracebacks, and third-party (httpx/litellm/uvicorn) log output.

Redaction contract reimplemented from OpenHands (MIT):
  - openhands/app_server/utils/logger.py  (SensitiveDataFilter)
  - tests/unit/utils/test_redact.py        (redact_* behavioral contract)
The OpenHands ``redact_*`` implementations live in the external ``openhands-sdk``
package (not vendored); these functions are a fresh reimplementation against the
documented test contract, not a copy.

Attach with :func:`install_redaction`. Records propagate up from descendant/
third-party loggers (httpx, litellm, ``deerflow.mcp.tools`` logging
``exc_info=True``) and are filtered by ancestor *handlers*, so the primary attach
is at the ROOT HANDLER level. ``uvicorn.access`` (``propagate=False``) is attached
at LOGGER level so its own records are scrubbed regardless of handler timing.
"""

from __future__ import annotations

import logging
import os
import re

REDACTED = "<redacted>"

# Env var name fragments whose values must never appear in logs. Kept tight to
# avoid over-collecting benign values (``_CODE`` was intentionally dropped — it
# matched HTTP_STATUS_CODE, EXIT_CODE, etc. and cascaded over benign text).
_SENSITIVE_ENV_FRAGMENTS = ("SECRET", "_KEY", "APIKEY", "_TOKEN", "PASSWORD", "CREDENTIAL")

# Minimum env value length to consider redacting — real secrets are long; a short
# value (e.g. "cli", "200") embedded in benign log text must not be scrubbed.
_MIN_ENV_VALUE_LEN = 8

# Key segments (from a ``_``-split, uppercased key) that mark a dict/header value
# as sensitive. Segment match (not substring) so TOKEN != TOKENIZER, SECRET !=
# SECRETARY.
_SENSITIVE_KEY_SEGMENTS = frozenset(
    {"TOKEN", "BEARER", "SECRET", "SECRETS", "PASSWORD", "PASSWD", "CREDENTIAL", "CREDENTIALS", "AUTHORIZATION", "APIKEY"}
)
# Compound key substrings that are unambiguously sensitive.
_SENSITIVE_KEY_SUBSTRINGS = ("API_KEY", "ACCESS_KEY", "PRIVATE_KEY", "CLIENT_SECRET")

# Known secret assignment names (``name=value`` / ``name='value'``).
_SENSITIVE_ATTR_NAMES = (
    "api_key",
    "apikey",
    "access_key",
    "aws_access_key_id",
    "aws_secret_access_key",
    "github_token",
    "gitlab_token",
    "jwt_secret",
    "llm_api_key",
    "openai_api_key",
    "anthropic_api_key",
    "tavily_api_key",
    "client_secret",
    "refresh_token",
    "access_token",
    "password",
)

# Token literals issued with recognizable prefixes. Specific prefixes first;
# the generic ``sk-`` catch-all runs LAST so it never clobbers a specific match.
_TOKEN_LITERAL_PATTERNS = [
    re.compile(r"tvly-[A-Za-z0-9_-]+"),
    re.compile(r"sk-proj-[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk-oh-[A-Za-z0-9_-]{20,}"),
    re.compile(r"gh[porsu]_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key id
    re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),  # JWT
    # Provider key prefixes adopted from the OpenHands SDK (redact.py:349-369).
    # Each has a hyphen/underscore the generic ``sk-`` catch-all stops at, so
    # they must be listed explicitly; all precede the generic entry below.
    re.compile(r"sk-or-v1-[A-Za-z0-9_-]{20,}"),  # OpenRouter
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),  # GROQ
    re.compile(r"hf_[A-Za-z0-9]{20,}"),  # HuggingFace
    re.compile(r"tgp_v1_[A-Za-z0-9_-]{20,}"),  # Together AI
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),  # GitHub PAT (fine-grained); gh[porsu]_ covers classic
    re.compile(r"ctx7sk-[A-Za-z0-9_-]{10,}"),  # Context7 MCP
    re.compile(r"cla_[A-Za-z0-9_-]{20,}"),  # Claude.ai MCP
    re.compile(r"sntryu_[A-Za-z0-9]{10,}"),  # Sentry
    re.compile(r"lin_api_[A-Za-z0-9]{10,}"),  # Linear
    re.compile(r"ATATT3x[A-Za-z0-9_-]{10,}"),  # Atlassian/Jira
    re.compile(r"sk-[A-Za-z0-9]{20,}"),  # generic OpenAI-style — MUST stay last
]

# Embedded ``scheme://user:pass@host`` credentials anywhere in text. Generalized
# from the SDK's https?://-only ``_EMBEDDED_URL_CREDENTIALS_RE`` (redact.py:177) to
# ANY URL scheme so DSNs (postgresql://, redis://, amqp://, mongodb+srv://) are
# covered: the checkpointer accepts a postgres DSN via ``connection_string``
# (checkpointer_config.py:19-25) whose embedded credentials would leak on any
# logged connection error/traceback. The userinfo class excludes ``/ @`` and
# whitespace so the match stops at the first credential boundary and never spans a
# path segment. The scheme length is BOUNDED ({0,15}) so per-position scanning is
# constant — keeping the filter linear on the unbounded logging hot path; an
# unbounded ``*`` is O(n^2) on long alnum runs without ``://`` (base64/tracebacks).
_EMBEDDED_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]{0,15}://)[^/@\s]+@")

# ``Authorization: Bearer <token>`` / ``Basic <creds>`` — keep the scheme, drop creds.
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._~+/=-]{8,})")

# ``name='value'`` / ``name=value`` assignment form (value class excludes closing
# brackets/parens/angles so surrounding punctuation is preserved).
_ATTR_ASSIGN_RE = re.compile(
    r"(?P<pre>(?:" + "|".join(re.escape(n) for n in _SENSITIVE_ATTR_NAMES) + r")\s*=\s*(?P<q>['\"]?))"
    r"(?P<val>[^'\"\s,}\])>]+)"
    r"(?P=q)",
    re.IGNORECASE,
)

# Quoted ``'KEY': 'VALUE'`` dict/header pair form.
_DICT_PAIR_RE = re.compile(
    r"(?P<pre>['\"](?P<key>[^'\"]+)['\"]\s*:\s*['\"])(?P<val>[^'\"]*)(?P<post>['\"])"
)

# URL query params whose values are secrets. The sensitive keyword must sit at the
# END of the param name (optionally followed by an id/key/token/secret suffix) so
# ``?tokenize=true`` is not mistaken for ``?token=...``.
_URL_PARAM_RE = re.compile(
    r"(?P<pre>[?&][A-Za-z0-9_-]*"
    r"(?:apikey|api_key|apitoken|access_token|tavilyapikey|token|secret|password)"
    r"(?:[_-]?(?:id|key|token|secret))?=)"
    r"(?P<val>[^&\s'\"<>]+)",
    re.IGNORECASE,
)


def _key_is_sensitive(key: str) -> bool:
    normalized = re.sub(r"[^A-Za-z0-9]", "_", key).upper()
    if set(normalized.split("_")) & _SENSITIVE_KEY_SEGMENTS:
        return True
    return any(sub in normalized for sub in _SENSITIVE_KEY_SUBSTRINGS)


def redact_api_key_literals(text: str) -> str:
    """Redact recognizable token literals (``tvly-``, ``sk-proj-``, ``ghp_``, JWTs, ...)."""
    for pattern in _TOKEN_LITERAL_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def redact_text_secrets(text: str) -> str:
    """Redact ``api_key='...'`` assignments, ``Bearer``/``Basic`` creds, and
    secret-keyed dict/header pairs."""
    text = _ATTR_ASSIGN_RE.sub(lambda m: f"{m.group('pre')}{REDACTED}{m.group('q')}", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)

    def _dict_sub(m: re.Match[str]) -> str:
        if _key_is_sensitive(m.group("key")):
            return f"{m.group('pre')}{REDACTED}{m.group('post')}"
        return m.group(0)

    return _DICT_PAIR_RE.sub(_dict_sub, text)


def redact_url_params(text: str) -> str:
    """Redact secret values in URL query params (``?apiKey=...``, ``?token=...``)."""
    return _URL_PARAM_RE.sub(lambda m: f"{m.group('pre')}{REDACTED}", text)


def redact_url_credentials(text: str) -> str:
    """Redact ``scheme://user:pass@host`` embedded credentials, keeping scheme+host.

    Masks the userinfo before the ``@`` in any embedded URL/DSN (postgres, redis,
    amqp, https, ...) so a credential-bearing connection string cannot leak via a
    logged connection error or traceback. A userinfo-only URL like
    ``https://user@host`` also has its (non-secret) username masked — identical to
    the upstream SDK behaviour and strictly fail-safe.

    Known limitation (matches the SDK): the userinfo class stops at the FIRST
    ``@``, so a password containing a raw, un-percent-encoded ``@`` leaks the
    trailing fragment (``redis://u:p@ss@host`` → ``redis://<redacted>@ss@host``).
    RFC 3986 requires such an ``@`` to be ``%40``-encoded, and an api-key-shaped
    password is already scrubbed by :func:`redact_api_key_literals` earlier in the
    filter. The first-``@`` class is deliberate: excluding ``@`` keeps the regex
    backtracking-free (linear), whereas anchoring to the last ``@`` reintroduces a
    ReDoS surface on the unbounded logging hot path.
    """
    return _EMBEDDED_URL_CREDENTIALS_RE.sub(r"\g<1>" + REDACTED + "@", text)


def _sensitive_env_values() -> list[tuple[str, re.Pattern[str]]]:
    """Env values worth redacting, each paired with a boundary-anchored matcher so
    a value is only replaced as a whole token (never mid-word)."""
    out: list[tuple[str, re.Pattern[str]]] = []
    for key, value in os.environ.items():
        key_upper = key.upper()
        if (
            len(value) >= _MIN_ENV_VALUE_LEN
            and value != "default"
            and any(f in key_upper for f in _SENSITIVE_ENV_FRAGMENTS)
        ):
            out.append((value, re.compile(r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])")))
    # Longest first so overlapping values redact fully before shorter substrings.
    return sorted(out, key=lambda pv: len(pv[0]), reverse=True)


class SensitiveDataFilter(logging.Filter):
    """A ``logging.Filter`` that scrubs secrets from every formatted log message.

    Fail-open: any error during redaction returns ``True`` so a redaction bug can
    never suppress a log line or crash the application.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            for value, matcher in _sensitive_env_values():
                if value in msg:
                    msg = matcher.sub(REDACTED, msg)
            msg = redact_api_key_literals(msg)
            msg = redact_text_secrets(msg)
            msg = redact_url_params(msg)
            msg = redact_url_credentials(msg)
            # Overwrite the message and clear args so downstream formatting does not
            # re-apply %-args over the already-formatted, redacted string. NOTE: a
            # future structured/JSON handler that serializes record.args separately
            # would see empty args + a pre-interpolated msg — revisit if one is added.
            record.msg = msg
            record.args = ()
        except Exception:  # noqa: BLE001 — logging must never crash the app
            return True
        return True


def _attach_to_handlers(handlers: list[logging.Handler]) -> None:
    for handler in handlers:
        if not any(isinstance(f, SensitiveDataFilter) for f in handler.filters):
            handler.addFilter(SensitiveDataFilter())


def install_redaction(root: bool = True, uvicorn_access: bool = True) -> None:
    """Attach a :class:`SensitiveDataFilter` (idempotent).

    - root handlers: catches propagated third-party records (httpx/litellm/mcp).
    - ``uvicorn.access`` LOGGER: attached at logger level so its own records are
      scrubbed independent of when/whether uvicorn installs its access handler
      (its logger has ``propagate=False``, so the root handler never sees them).
    """
    if root:
        _attach_to_handlers(logging.getLogger().handlers)
    if uvicorn_access:
        access_logger = logging.getLogger("uvicorn.access")
        if not any(isinstance(f, SensitiveDataFilter) for f in access_logger.filters):
            access_logger.addFilter(SensitiveDataFilter())
        _attach_to_handlers(access_logger.handlers)
