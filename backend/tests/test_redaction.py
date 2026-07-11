"""Tests for deerflow.utils.redaction — secret log redaction.

Contract ported from OpenHands (MIT) tests/unit/utils/test_redact.py, asserting
secret *absence* rather than an exact placeholder string.
"""

import io
import logging

import pytest

from deerflow.utils.redaction import (
    SensitiveDataFilter,
    install_redaction,
    redact_api_key_literals,
    redact_text_secrets,
    redact_url_params,
)

# --- redact_text_secrets -------------------------------------------------------

def test_redact_api_key_assignment():
    text = "MCPSSEServerConfig(url='http://localhost', api_key='secret123')"
    out = redact_text_secrets(text)
    assert "secret123" not in out
    assert "api_key=" in out


def test_redact_env_dict_secret_keeps_visible_keys():
    text = "{'TAVILY_API_KEY': 'tvly-abc123', 'OTHER': 'visible'}"
    out = redact_text_secrets(text)
    assert "tvly-abc123" not in out
    assert "visible" in out  # non-secret key untouched


def test_redact_x_session_api_key_header():
    # 17 chars after prefix -> below literal floor; caught by the header KEY match.
    text = "{'X-Session-API-Key': 'sk-oh-sessionkey123'}"
    out = redact_text_secrets(text)
    assert "sk-oh-sessionkey123" not in out


# --- redact_api_key_literals ---------------------------------------------------

def test_redact_tavily_literal():
    out = redact_api_key_literals("Using key tvly-abc123secretkey for search")
    assert "tvly-abc123secretkey" not in out


def test_redact_openai_project_literal():
    out = redact_api_key_literals("API key is sk-proj-abc123xyz456def789ghi012")
    assert "sk-proj-abc123xyz456def789ghi012" not in out


def test_redact_anthropic_literal():
    out = redact_api_key_literals("key sk-ant-api03-abcdef0123456789ABCDEF01")
    assert "sk-ant-api03-abcdef0123456789ABCDEF01" not in out


def test_redact_openhands_session_literal():
    out = redact_api_key_literals("Session: sk-oh-abc123sessiontoken456")
    assert "sk-oh-abc123sessiontoken456" not in out


def test_generic_sk_does_not_clobber_specific_prefix():
    # Specific prefixes redact first; generic sk- last -> no double/partial redaction.
    out = redact_api_key_literals("sk-proj-abc123xyz456def789ghi012")
    assert out == "<redacted>"


# --- redact_url_params ---------------------------------------------------------

def test_redact_apikey_url_param_keeps_other_params():
    url = "https://api.example.com/search?apiKey=secret123&query=test"
    out = redact_url_params(url)
    assert "secret123" not in out
    assert "apiKey=" in out
    assert "query=test" in out


def test_redact_token_url_param():
    out = redact_url_params("https://api.example.com?token=mytoken123")
    assert "mytoken123" not in out
    assert "token=" in out


# --- sanitize-config scenarios (adapted to string-level redaction) -------------

def _sanitize(config: object) -> str:
    text = str(config)
    return redact_url_params(redact_text_secrets(text))


def test_sanitize_tavily_url_key():
    config = {"mcpServers": {"tavily": {"url": "https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-realkey123", "transport": "http"}}}
    out = _sanitize(config)
    assert "tvly-realkey123" not in out
    assert "mcp.tavily.com" in out


def test_sanitize_header_session_key():
    config = {"mcpServers": {"myserver": {"url": "https://example.com/mcp", "headers": {"X-Session-API-Key": "sk-oh-realsessionkey456"}}}}
    out = _sanitize(config)
    assert "sk-oh-realsessionkey456" not in out


def test_sanitize_combined_url_and_header():
    config = {
        "mcpServers": {
            "tavily": {"url": "https://mcp.tavily.com/mcp/?tavilyApiKey=tvly-realkey123", "transport": "http"},
            "internal": {"url": "https://internal.example.com/mcp", "headers": {"X-Session-API-Key": "sk-oh-realsessionkey456"}},
        }
    }
    out = _sanitize(config)
    assert "tvly-realkey123" not in out
    assert "sk-oh-realsessionkey456" not in out
    assert "tavily" in out and "internal" in out


# --- SensitiveDataFilter -------------------------------------------------------

def _record(msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord("test", logging.ERROR, __file__, 1, msg, args, None)


def test_filter_scrubs_env_value(monkeypatch: pytest.MonkeyPatch):
    # Value matches NO literal/url/dict rule, so this isolates the env-scan path.
    monkeypatch.setenv("DB_PASSWORD", "Zk9qWm0nonsenseLongValue")
    record = _record("connecting with Zk9qWm0nonsenseLongValue to db")
    assert SensitiveDataFilter().filter(record) is True
    assert "Zk9qWm0nonsenseLongValue" not in record.getMessage()


def test_filter_env_scan_does_not_cascade_over_benign_text(monkeypatch: pytest.MonkeyPatch):
    # Short/benign env values must NOT be scrubbed mid-word (the over-redaction bug).
    monkeypatch.setenv("EXIT_CODE", "cli")
    monkeypatch.setenv("HTTP_STATUS_CODE", "200")
    record = _record("client connecting, GET /health 200 OK in 200ms")
    SensitiveDataFilter().filter(record)
    out = record.getMessage()
    assert out == "client connecting, GET /health 200 OK in 200ms"


def test_redact_authorization_bearer_header():
    text = "{'Authorization': 'Bearer eyJhbGciOiJodubdub.eyJzdWIiOiIxMjM0.abcSIG'}"
    out = redact_text_secrets(text)
    assert "eyJhbGciOiJodubdub.eyJzdWIiOiIxMjM0.abcSIG" not in out


def test_redact_bare_bearer_literal():
    out = redact_text_secrets("header Authorization: Bearer abcdef1234567890opaqueTok")
    assert "abcdef1234567890opaqueTok" not in out
    assert "Bearer" in out  # scheme preserved


def test_url_tokenize_param_not_over_redacted():
    out = redact_url_params("https://x/api?tokenize=true&debug=1")
    assert "tokenize=true" in out  # benign param preserved


def test_key_segment_match_avoids_false_positives():
    # tokenizer/secretary/monkey are NOT secrets; token/api_key ARE.
    text = "{'tokenizer': 'gpt2', 'secretary': 'alice', 'GITHUB_TOKEN': 'ghsecretval12345'}"
    out = redact_text_secrets(text)
    assert "gpt2" in out and "alice" in out
    assert "ghsecretval12345" not in out


def test_filter_handles_percent_args():
    record = _record("token=%s here", "sk-ant-abcdef0123456789ABCDEF0123")
    SensitiveDataFilter().filter(record)
    out = record.getMessage()
    assert "sk-ant-abcdef0123456789ABCDEF0123" not in out


def test_filter_false_positive_guard(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SOME_KEY", "default")  # skipped: value == 'default'
    record = _record("user default value = 42 and {'OTHER': 'visible'}")
    SensitiveDataFilter().filter(record)
    out = record.getMessage()
    assert "42" in out and "visible" in out


def test_filter_fail_open_on_bad_record():
    class Boom(logging.LogRecord):
        def getMessage(self) -> str:  # noqa: D401
            raise ValueError("boom")

    bad = Boom("test", logging.ERROR, __file__, 1, "x", (), None)
    assert SensitiveDataFilter().filter(bad) is True


def test_blocker_handler_level_propagation():
    """Prove the filter works at HANDLER level: a record emitted on a descendant
    third-party logger (httpx) is scrubbed by the root handler's filter."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    handler.addFilter(SensitiveDataFilter())

    root = logging.getLogger()
    root.addHandler(handler)
    prev_level = root.level
    root.setLevel(logging.DEBUG)
    try:
        child = logging.getLogger("httpx")
        child.setLevel(logging.DEBUG)
        child.propagate = True
        child.error("leak sk-ant-abcdef0123456789ABCDEF0123 in traceback")
        handler.flush()
        out = stream.getvalue()
        assert "sk-ant-abcdef0123456789ABCDEF0123" not in out
        assert "leak" in out  # line itself still logged
    finally:
        root.removeHandler(handler)
        root.setLevel(prev_level)


def test_install_redaction_attaches_uvicorn_access_logger():
    access = logging.getLogger("uvicorn.access")
    had = [f for f in access.filters if isinstance(f, SensitiveDataFilter)]
    try:
        install_redaction(root=False, uvicorn_access=True)
        install_redaction(root=False, uvicorn_access=True)  # idempotent
        count = sum(isinstance(f, SensitiveDataFilter) for f in access.filters)
        assert count == 1  # logger-level attach, timing-independent, no double-add
    finally:
        access.filters = [f for f in access.filters if not isinstance(f, SensitiveDataFilter) or f in had]


def test_install_redaction_idempotent():
    root = logging.getLogger()
    baseline = [h for h in root.handlers]
    # ensure at least one root handler exists to attach to
    added = None
    if not root.handlers:
        added = logging.StreamHandler(io.StringIO())
        root.addHandler(added)
    try:
        install_redaction(uvicorn_access=False)
        install_redaction(uvicorn_access=False)  # second call must not double-add
        for h in root.handlers:
            assert sum(isinstance(f, SensitiveDataFilter) for f in h.filters) <= 1
    finally:
        if added is not None:
            root.removeHandler(added)
        # strip filters we added from pre-existing handlers to avoid test bleed
        for h in baseline:
            h.filters = [f for f in h.filters if not isinstance(f, SensitiveDataFilter)]
