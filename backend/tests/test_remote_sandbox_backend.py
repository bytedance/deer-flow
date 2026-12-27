from __future__ import annotations

import json
import logging
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
import yaml

import deerflow.skills.storage as storage_mod
from deerflow.community.aio_sandbox import remote_backend as remote_backend_mod
from deerflow.community.aio_sandbox.backend import SandboxCreationError
from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend
from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo
from deerflow.config.app_config import AppConfig
from deerflow.config.paths import SkillSandboxScope
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.sandbox.exceptions import SandboxRecoveryDeferredError
from deerflow.skills.types import SkillCategory

_PAYLOAD_UNSET = object()


class _StubResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        payload: object = _PAYLOAD_UNSET,
        json_exc: Exception | None = None,
        headers: dict | None = None,
    ):
        self.status_code = status_code
        # An explicit payload=None models a JSON null body; only an omitted
        # payload defaults to an empty object.
        self._payload = {} if payload is _PAYLOAD_UNSET else payload
        self._json_exc = json_exc
        self.headers = headers or {}
        self.ok = 200 <= status_code < 400
        self.text = ""

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            error = requests.HTTPError(f"HTTP {self.status_code}")
            error.response = self
            raise error

    def json(self) -> object:
        if self._json_exc is not None:
            raise self._json_exc
        return self._payload


@pytest.mark.parametrize("status", ["Running", "Pending", "Terminating", "Failed"])
def test_absence_requires_missing_pod_not_an_unhealthy_phase(monkeypatch, status):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="test-key")
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs["headers"]))
        return _StubResponse(payload={"sandbox_id": "sandbox-id", "exists": True, "status": status})

    monkeypatch.setattr(requests, "get", get)

    assert backend.is_absent("sandbox-id") is False
    assert calls == [("http://provisioner:8002/api/sandboxes/sandbox-id/presence", {"X-API-Key": "test-key"})]


def test_absence_accepts_only_confirmed_not_found(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(payload={"sandbox_id": "sandbox-id", "exists": False}))
    assert backend.is_absent("sandbox-id") is True
    # Old provisioners can report 404 for a missing Service while the Pod lives.
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(status_code=404))
    with pytest.raises(RuntimeError):
        backend.is_absent("sandbox-id")


@pytest.mark.parametrize("payload", [{}, {"exists": False}, {"sandbox_id": "another-id", "exists": False}, {"sandbox_id": "sandbox-id", "exists": "false"}])
def test_absence_rejects_unattested_or_mismatched_responses(monkeypatch, payload):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(payload=payload))
    with pytest.raises(RuntimeError):
        backend.is_absent("sandbox-id")


@pytest.mark.parametrize("generation", ["pod-generation", None])
def test_runtime_inspection_preserves_pod_identity_without_a_service(monkeypatch, generation):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="test-key")
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs["headers"]))
        return _StubResponse(payload={"sandbox_id": "sandbox-id", "exists": True, "container_id": generation})

    monkeypatch.setattr(requests, "get", get)

    info = backend.inspect_runtime("sandbox-id")
    assert info.sandbox_id == "sandbox-id"
    assert info.container_id == generation
    assert info.sandbox_url == ""
    assert calls == [("http://provisioner:8002/api/sandboxes/sandbox-id/presence", {"X-API-Key": "test-key"})]


def test_runtime_inspection_returns_none_only_after_attested_absence(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(payload={"sandbox_id": "sandbox-id", "exists": False}))
    assert backend.inspect_runtime("sandbox-id") is None


@pytest.mark.parametrize(
    "payload",
    [
        {"sandbox_id": "sandbox-id", "exists": True, "container_id": False},
        {"sandbox_id": "sandbox-id", "exists": True, "container_id": ""},
        {"sandbox_id": "sandbox-id", "exists": False, "container_id": "still-present"},
    ],
)
def test_runtime_inspection_rejects_inconsistent_generation_metadata(monkeypatch, payload):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(payload=payload))
    with pytest.raises(RuntimeError):
        backend.inspect_runtime("sandbox-id")


@pytest.mark.parametrize("status_code", [204, 206, 302], ids=["no-content", "partial-content", "redirect"])
def test_runtime_inspection_rejects_a_non_200_response(monkeypatch, status_code):
    """Only a direct 200 attests Pod presence or absence."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(status_code=status_code))

    with pytest.raises(RuntimeError, match=f"unconfirmed HTTP {status_code}"):
        backend.inspect_runtime("sandbox-id")


@pytest.mark.parametrize("failure", [requests.ConnectionError("provisioner unavailable"), ValueError("invalid response JSON")])
def test_runtime_inspection_errors_do_not_attest_absence(monkeypatch, failure):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def get(*_args, **_kwargs):
        if isinstance(failure, requests.RequestException):
            raise failure
        return _StubResponse(json_exc=failure)

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(RuntimeError):
        backend.inspect_runtime("sandbox-id")


@pytest.mark.parametrize(
    "container_path",
    [
        "/",
        "relative-skills",
        "//custom-skills",
        "/custom//skills",
        "/custom/../skills",
        "/mnt",
        "/mnt/user-data/skills",
        "/mnt/acp-workspace/skills",
        "/mnt/integrations/lark-cli/skills",
    ],
)
def test_skills_container_path_rejects_unsafe_or_noncanonical_roots(
    container_path,
):
    with pytest.raises(ValueError):
        remote_backend_mod._normalize_skills_container_path(container_path)


def test_skills_container_path_accepts_isolated_custom_root():
    assert remote_backend_mod._normalize_skills_container_path("/custom-skills") == "/custom-skills"


def test_list_running_delegates_to_provisioner_list(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    sandbox_info = SandboxInfo(sandbox_id="test-id", sandbox_url="http://localhost:8080")

    def mock_list():
        return [sandbox_info]

    monkeypatch.setattr(backend, "_provisioner_list", mock_list)

    assert backend.list_running() == [sandbox_info]


def test_provisioner_list_returns_sandbox_infos(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        assert url == "http://provisioner:8002/api/sandboxes"
        assert timeout == 10
        assert headers == {}
        return _StubResponse(
            payload={
                "sandboxes": [
                    {"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"},
                ],
                "count": 1,
            }
        )

    monkeypatch.setattr(requests, "get", mock_get)

    infos = backend._provisioner_list()
    assert len(infos) == 1
    assert infos[0].sandbox_id == "abc123"
    assert infos[0].sandbox_url == "http://k3s:31001"


def test_provisioner_list_marks_insufficient_shell_capacity_for_replacement(monkeypatch):
    backend = RemoteSandboxBackend(
        "http://provisioner:8002",
        max_shell_sessions=13,
    )

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(
            payload={
                "sandboxes": [
                    {
                        "sandbox_id": "abc123",
                        "sandbox_url": "http://k3s:31001",
                        "max_shell_sessions": 10,
                    }
                ],
                "count": 1,
            }
        )

    monkeypatch.setattr(requests, "get", mock_get)

    infos = backend._provisioner_list()

    assert len(infos) == 1
    assert infos[0].requires_replacement is True


def test_provisioner_list_sends_auth_header_when_api_key_set(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    captured: list[dict] = []

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        captured.append({"headers": headers})
        return _StubResponse(payload={"sandboxes": [], "count": 0})

    monkeypatch.setattr(requests, "get", mock_get)

    backend._provisioner_list()
    assert captured[0]["headers"] == {"X-API-Key": "secret"}


def test_shipped_provisioner_example_sends_the_key(monkeypatch):
    # The provisioner answers 401 to every /api/* request without the key, so
    # uncommenting the example must also configure it.
    example = (Path(__file__).resolve().parents[2] / "config.example.yaml").read_text(encoding="utf-8")
    block = example.split("# Option 4: Provisioner-managed AIO Sandbox", 1)[1].split("\n\n", 1)[0]
    lines = block[block.index("# sandbox:") :].splitlines()
    uncommented = yaml.safe_load("\n".join(line.removeprefix("# ") for line in lines))
    monkeypatch.setenv("PROVISIONER_API_KEY", "example-key")
    sandbox = SandboxConfig(**AppConfig.resolve_env_variables(uncommented)["sandbox"])
    backend = RemoteSandboxBackend(sandbox.provisioner_url, api_key=sandbox.provisioner_api_key or "")
    captured: list[dict] = []

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        captured.append({"url": url, "headers": headers})
        return _StubResponse(payload={"sandboxes": [], "count": 0})

    monkeypatch.setattr(requests, "get", mock_get)

    backend._provisioner_list()
    assert captured == [{"url": "http://provisioner:8002/api/sandboxes", "headers": {"X-API-Key": "example-key"}}]


def test_provisioner_list_sends_stripped_key_when_configured_key_has_whitespace(monkeypatch):
    # A Secret mounted through envFrom keeps its trailing newline; the raw
    # value would make requests refuse the header before anything is sent.
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret\r\n")
    captured: list[dict] = []

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        captured.append({"headers": headers})
        return _StubResponse(payload={"sandboxes": [], "count": 0})

    monkeypatch.setattr(requests, "get", mock_get)

    backend._provisioner_list()
    assert captured[0]["headers"] == {"X-API-Key": "secret"}


def test_provisioner_list_sends_no_header_for_whitespace_only_key(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key=" \r\n")
    captured: list[dict] = []

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        captured.append({"headers": headers})
        return _StubResponse(payload={"sandboxes": [], "count": 0})

    monkeypatch.setattr(requests, "get", mock_get)

    backend._provisioner_list()
    assert captured[0]["headers"] == {}


def test_provisioner_list_redacts_key_from_transport_refusal(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    refusal = requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'secret\\r\\n'")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise refusal

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()
    assert "secret" not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)


def test_provisioner_list_reports_the_validated_error_fields(monkeypatch):
    """A 500 names the failure with machine-readable fields, not free-form detail."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = _StubResponse(
        status_code=500,
        payload={
            "detail": "Failed to inspect sandbox abc123: HTTP 503",
            "error_code": "pod_inspect_failed",
            "sandbox_id": "abc123",
        },
    )
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()

    assert str(excinfo.value) == "Provisioner list_running failed: HTTP 500 (error_code=pod_inspect_failed, sandbox_id=abc123)"


def test_provisioner_list_never_copies_free_form_error_detail(monkeypatch):
    """A proxy can rewrite `detail` to echo headers in any encoding; none is copied."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="a b/c")
    response = _StubResponse(
        status_code=500,
        payload={
            "detail": "upstream rejected key a%20b/c and a%20b%2Fc",
            "error_code": "service_list_failed",
            "sandbox_id": "abc123",
        },
    )
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()

    message = str(excinfo.value)
    assert message == "Provisioner list_running failed: HTTP 500 (error_code=service_list_failed, sandbox_id=abc123)"
    assert "a%20b" not in message
    assert "upstream rejected" not in message


@pytest.mark.parametrize("sandbox_id", ["{key}", "sbx-{key}-suffix"], ids=["whole-id", "id-containing-key"])
def test_provisioner_list_redacts_a_key_echoed_as_the_error_sandbox_id(monkeypatch, sandbox_id):
    """The sandbox id comes from the same untrusted body, and its charset is a key's."""
    key = "dGhpcy1pcy1hLXZlcnktc2VjcmV0LWFwaS1rZXktMDAwMDAwMDA"
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key=key)
    response = _StubResponse(
        status_code=500,
        payload={
            "detail": "free-form",
            "error_code": "pod_inspect_failed",
            "sandbox_id": sandbox_id.format(key=key),
        },
    )
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()

    message = str(excinfo.value)
    assert key not in message
    assert message == f"Provisioner list_running failed: HTTP 500 (error_code=pod_inspect_failed, sandbox_id={sandbox_id.format(key='[REDACTED]')})"


def test_provisioner_destroy_redacts_a_percent_encoded_key_in_the_reason_phrase(monkeypatch):
    """``raise_for_status()`` splices the proxy-chosen reason into the error text."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="a b/c")
    response = requests.Response()
    response.status_code = 502
    response.reason = "upstream rejected X-API-Key a%20b%2Fc"
    response.url = "http://provisioner:8002/api/sandboxes/abc"
    monkeypatch.setattr(requests, "delete", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_destroy("abc")

    message = str(excinfo.value)
    assert "a%20b" not in message.lower()
    assert "[REDACTED]" in message


def test_provisioner_destroy_redacts_an_html_escaped_key_in_the_reason_phrase(monkeypatch):
    """A proxy HTML error page can escape the echoed key before the reason phrase."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="a&b")
    response = requests.Response()
    response.status_code = 502
    response.reason = "upstream rejected X-API-Key a&amp;b"
    response.url = "http://provisioner:8002/api/sandboxes/abc"
    monkeypatch.setattr(requests, "delete", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_destroy("abc")

    message = str(excinfo.value)
    assert "a&amp;b" not in message
    assert "[REDACTED]" in message


@pytest.mark.parametrize(
    ("key", "text", "spelling"),
    [
        ("a&b", "bad key a%26b echoed", "a%26b"),
        ("a b", "bad key a%20b echoed", "a%20b"),
        ("a b", "bad key a+b echoed", "a+b"),
        ("é", "bad key %C3%A9 echoed", "%C3%A9"),
        ("é", "bad key %c3%a9 echoed", "%c3%a9"),
        ("a/b", "bad key a%2fb echoed", "a%2fb"),
        ("ab=c", "bad key ab%3dc echoed", "ab%3dc"),
        ('ab"cd', 'bad key ab"cd echoed', 'ab"cd'),
        ('ab"cd', 'bad key ab\\"cd echoed', 'ab\\"cd'),
        ('é"x', 'bad key é\\"x echoed', 'é\\"x'),
        ("abc  def", "bad key abc def echoed", "abc"),
        ("a.b*c", "bad key a.b*c echoed", "a.b*c"),
        ("a/b/c", "bad key a%2Fb%2fc echoed", "a%2Fb%2fc"),
        ("é/x", "bad key %C3%a9%2fx echoed", "%C3%a9%2fx"),
        ("a\t  b", "bad key a\\t  b echoed", "a\\t"),
        ("a\t  b", "bad key a\\t b echoed", "a\\t"),
        ("a-b", "bad key a%2Db echoed", "a%2Db"),
        ("a-b", "bad key %61%2db echoed", "%61%2db"),
        ("a_b", "bad key a%5Fb echoed", "a%5Fb"),
        ("a.b", "bad key a%2Eb echoed", "a%2Eb"),
        ("a~b", "bad key a%7Eb echoed", "a%7Eb"),
        ("a/b", "bad key a\\/b echoed", "a\\/b"),
        ("é", "bad key \\u00E9 echoed", "\\u00E9"),
        ("é", "bad key \\u00e9 echoed", "\\u00e9"),
        ("a&b", "bad key a&amp;b echoed", "a&amp;b"),
        ('a"b', "bad key a&quot;b echoed", "a&quot;b"),
    ],
    ids=[
        "ampersand",
        "percent-space",
        "plus-space",
        "non-ascii",
        "lower-non-ascii",
        "lower-slash",
        "lower-equals",
        "quoted-verbatim",
        "quoted-escaped",
        "non-ascii-quoted",
        "collapsed-whitespace",
        "regex-metacharacters",
        "mixed-case-percent",
        "mixed-case-non-ascii",
        "escaped-whitespace-verbatim",
        "escaped-whitespace-collapsed",
        "unreserved-dash-percent",
        "full-percent-encoded",
        "unreserved-underscore-percent",
        "unreserved-dot-percent",
        "unreserved-tilde-percent",
        "json-escaped-slash",
        "json-unicode-upper",
        "json-unicode-lower",
        "html-ampersand",
        "html-quote",
    ],
)
def test_safe_error_text_redacts_every_spelling_of_the_key(key, text, spelling):
    """A proxy reason phrase or transport error can echo any encoded key spelling."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key=key)

    message = backend._safe_error_text(text)

    assert spelling not in message
    assert "[REDACTED]" in message


def test_provisioner_list_survives_a_key_that_cannot_be_percent_encoded(monkeypatch):
    """A lone surrogate in the key must not raise from the error path itself."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="\ud800")

    def mock_get(*_args, **_kwargs):
        raise UnicodeEncodeError("latin-1", "\ud800", 0, 1, "ordinal not in range(256)")

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="Provisioner list_running failed"):
        backend._provisioner_list()


@pytest.mark.parametrize("error_code", sorted(remote_backend_mod._PROVISIONER_LISTING_ERROR_CODES))
def test_provisioner_list_accepts_every_known_error_code(monkeypatch, error_code):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = _StubResponse(status_code=500, payload={"detail": "free-form", "error_code": error_code})
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()

    assert str(excinfo.value) == f"Provisioner list_running failed: HTTP 500 (error_code={error_code})"


@pytest.mark.parametrize(
    ("payload", "json_exc", "expected_suffix"),
    [
        ({"detail": "free-form echo"}, None, ""),
        (None, None, ""),
        (["detail"], None, ""),
        ({"error_code": "unknown_code", "sandbox_id": "abc123"}, None, " (sandbox_id=abc123)"),
        ({"error_code": ["pod_inspect_failed"], "sandbox_id": "abc123"}, None, " (sandbox_id=abc123)"),
        ({"error_code": 42}, None, ""),
        ({"error_code": "pod_inspect_failed", "sandbox_id": "abc 123"}, None, " (error_code=pod_inspect_failed)"),
        ({"error_code": "pod_inspect_failed", "sandbox_id": "a%20b"}, None, " (error_code=pod_inspect_failed)"),
        ({"error_code": "pod_inspect_failed", "sandbox_id": "abc\n123"}, None, " (error_code=pod_inspect_failed)"),
        ({"error_code": "pod_inspect_failed", "sandbox_id": 7}, None, " (error_code=pod_inspect_failed)"),
        ({"error_code": "pod_inspect_failed", "sandbox_id": "a" * 65}, None, " (error_code=pod_inspect_failed)"),
        (None, ValueError("Expecting value"), ""),
        (None, RecursionError("maximum recursion depth exceeded"), ""),
    ],
    ids=[
        "detail-only",
        "null-body",
        "non-object",
        "unknown-code",
        "unhashable-code",
        "non-str-code",
        "id-with-space",
        "id-percent-encoded",
        "id-control-char",
        "non-str-id",
        "overlong-id",
        "non-json",
        "recursion",
    ],
)
def test_provisioner_list_omits_unusable_error_fields(monkeypatch, payload, json_exc, expected_suffix):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = _StubResponse(status_code=500, payload=payload, json_exc=json_exc)
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()

    assert str(excinfo.value) == f"Provisioner list_running failed: HTTP 500{expected_suffix}"


def test_provisioner_list_omits_a_proxy_error_body(monkeypatch):
    """A non-provisioner error page is not copied, even when it echoes headers."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="a&b")
    response = _StubResponse(status_code=502, json_exc=ValueError("Expecting value"))
    response.text = "proxy error: X-API-Key: a&amp;b; path=/api/sandboxes%20"
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()

    message = str(excinfo.value)
    assert message == "Provisioner list_running failed: HTTP 502"
    assert "a&amp;b" not in message
    assert "a%20" not in message


def test_provisioner_list_tolerates_a_response_without_json(monkeypatch):
    class NoJsonResponse:
        status_code = 500

        def raise_for_status(self):
            error = requests.HTTPError("HTTP 500")
            error.response = self
            raise error

    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = NoJsonResponse()
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()

    assert str(excinfo.value) == "Provisioner list_running failed: HTTP 500"


def test_transport_refusal_does_not_reexpand_the_redaction_marker(monkeypatch):
    """A key that is a substring of the marker must be replaced once."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="REDACTED")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise requests.exceptions.InvalidHeader("bad key 'REDACTED' here")

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()

    message = str(excinfo.value)
    assert "[[REDACTED]]" not in message
    assert "bad key '[REDACTED]' here" in message


@pytest.mark.parametrize("status_code", [204, 206, 302], ids=["no-content", "partial-content", "redirect"])
def test_provisioner_list_rejects_a_non_200_response(monkeypatch, status_code):
    """`raise_for_status()` accepts 1xx/2xx/3xx; only HTTP 200 confirms a complete listing."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = _StubResponse(
        status_code=status_code,
        payload={"sandboxes": [{"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"}], "count": 1},
    )
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError, match=f"returned HTTP {status_code}"):
        backend._provisioner_list()


def test_provisioner_list_does_not_follow_redirects(monkeypatch):
    """requests follows redirects by default and forwards X-API-Key to the target."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    captured: list[bool] = []

    def mock_get(*_args, **_kwargs):
        captured.append(_kwargs.get("allow_redirects", True))
        return _StubResponse(status_code=302, payload={"sandboxes": [], "count": 0})

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="HTTP 302"):
        backend._provisioner_list()

    assert captured == [False]


@pytest.mark.parametrize(
    ("operation", "method"),
    [
        ("list", "GET"),
        ("presence", "GET"),
        ("status", "GET"),
        ("discover", "GET"),
        ("create", "POST"),
        ("destroy", "DELETE"),
        ("destroy_generation", "DELETE"),
    ],
    ids=["list", "presence", "status", "discover", "create", "destroy", "destroy-generation"],
)
def test_provisioner_requests_do_not_follow_redirects(monkeypatch, operation, method):
    """Every provisioner call must refuse a redirect before X-API-Key reaches the target."""
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    calls: list[tuple[str, bool]] = []

    def respond(verb):
        def handler(_url, **_kwargs):
            calls.append((verb, _kwargs.get("allow_redirects", True)))
            return _StubResponse(status_code=302)

        return handler

    monkeypatch.setattr(requests, "get", respond("GET"))
    monkeypatch.setattr(requests, "post", respond("POST"))
    monkeypatch.setattr(requests, "delete", respond("DELETE"))
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)

    if operation == "list":
        with pytest.raises(RuntimeError):
            backend._provisioner_list()
    elif operation == "presence":
        with pytest.raises(RuntimeError):
            backend.inspect_runtime("abc123")
    elif operation == "status":
        with pytest.raises(RuntimeError):
            backend._provisioner_is_alive("abc123")
    elif operation == "discover":
        with pytest.raises(SandboxRecoveryDeferredError):
            backend._provisioner_discover("abc123")
    elif operation == "create":
        with pytest.raises(RuntimeError):
            backend._provisioner_create(None, "abc123")
    elif operation == "destroy":
        with pytest.raises(RuntimeError):
            backend._provisioner_destroy("abc123")
    else:
        with pytest.raises(RuntimeError):
            backend.destroy_generation(SandboxInfo("abc123", "http://sandbox", container_id="pod-uid"))

    assert calls == [(method, False)]


@pytest.mark.parametrize("failure", ["transport", "decode"], ids=["request-exception", "value-error"])
def test_listing_failure_chain_never_carries_the_key(monkeypatch, failure):
    # Upstream logger.exception / exc_info=True callers print the whole cause
    # chain; the unredacted transport exception must not survive in it.
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")

    def mock_get(*_args, **_kwargs):
        if failure == "transport":
            raise requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'secret\\r\\n'")
        return _StubResponse(json_exc=ValueError("invalid JSON carrying 'secret'"))

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError) as excinfo:
        backend._provisioner_list()
    assert excinfo.value.__suppress_context__ is True
    rendered = "".join(traceback.format_exception(type(excinfo.value), excinfo.value, excinfo.value.__traceback__))
    assert "secret" not in rendered
    assert "[REDACTED]" in rendered


@pytest.mark.parametrize(
    "payload",
    [
        {"sandboxes": [{"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"}], "count": 2},
        {"sandboxes": [], "count": 2},
        {"sandboxes": [], "count": "0"},
        {"sandboxes": [], "count": True},
        {"sandboxes": [], "count": None},
    ],
    ids=["fewer-than-count", "empty-with-count", "string-count", "bool-count", "null-count"],
)
def test_provisioner_list_rejects_a_count_mismatch(monkeypatch, payload):
    """A truncated listing would drain the grace timers of the sandboxes it omitted."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = _StubResponse(payload=payload)
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError, match="count does not match"):
        backend._provisioner_list()


def test_provisioner_list_accepts_a_complete_listing(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = _StubResponse(payload={"sandboxes": [{"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"}], "count": 1})
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    infos = backend._provisioner_list()

    assert [info.sandbox_id for info in infos] == ["abc123"]


def test_provisioner_list_raises_when_count_field_is_missing(monkeypatch):
    """A listing without its corroborating count cannot prove completeness."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = _StubResponse(payload={"sandboxes": [{"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"}]})
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError, match="no count field"):
        backend._provisioner_list()


def test_create_failure_redacts_key_from_error_and_log(monkeypatch, caplog):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    refusal = requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'secret\\r\\n'")

    def mock_post(url: str, json=None, timeout: int = 0, headers=None, **_kwargs):
        raise refusal

    monkeypatch.setattr(requests, "post", mock_post)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError, match="Provisioner create failed") as excinfo:
            backend.create("thread-1", "abc123", user_id="user-1")
    assert "secret" not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)
    assert "secret" not in caplog.text


def test_inspect_runtime_failure_redacts_key_from_error(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    refusal = requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'secret\\r\\n'")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise refusal

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="Could not inspect runtime") as excinfo:
        backend.inspect_runtime("abc123")
    assert "secret" not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)


def test_transport_refusal_chain_never_carries_the_key(monkeypatch):
    # Upstream logger.exception / exc_info=True callers print the whole cause
    # chain; the unredacted transport exception must not survive in it.
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    refusal = requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'secret\\r\\n'")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise refusal

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError) as excinfo:
        backend.inspect_runtime("abc123")
    rendered = "".join(traceback.format_exception(type(excinfo.value), excinfo.value, excinfo.value.__traceback__))
    assert "secret" not in rendered
    assert "[REDACTED]" in rendered


def test_redaction_scrubs_repr_escaped_interior_whitespace(monkeypatch):
    # A multi-line Secret value keeps interior newlines after strip; the
    # transport quotes it repr-escaped, so the raw substring never matches.
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="sec\nret")
    refusal = requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'sec\\nret'")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise refusal

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError) as excinfo:
        backend.inspect_runtime("abc123")
    message = str(excinfo.value)
    assert "sec\\nret" not in message
    assert "sec\nret" not in message
    assert "[REDACTED]" in message


def test_destroy_failure_redacts_key_from_error(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    refusal = requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'secret\\r\\n'")

    def mock_delete(url: str, timeout: int, headers=None, **_kwargs):
        raise refusal

    monkeypatch.setattr(requests, "delete", mock_delete)

    with pytest.raises(RuntimeError, match="Provisioner destroy failed") as excinfo:
        backend.destroy(SandboxInfo(sandbox_id="abc123", sandbox_url="http://k3s:31001"))
    assert "secret" not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)


def test_health_check_failure_redacts_key_from_error(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    refusal = requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'secret\\r\\n'")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise refusal

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="Provisioner health check failed") as excinfo:
        backend.is_alive(SandboxInfo(sandbox_id="abc123", sandbox_url="http://k3s:31001"))
    assert "secret" not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)


def test_discover_failure_redacts_key_from_log(monkeypatch, caplog):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    refusal = requests.exceptions.InvalidHeader("Invalid leading whitespace, reserved character(s), or return character(s) in header value: 'secret\\r\\n'")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise refusal

    monkeypatch.setattr(requests, "get", mock_get)

    with caplog.at_level(logging.DEBUG, logger="deerflow.community.aio_sandbox.remote_backend"):
        with pytest.raises(SandboxRecoveryDeferredError) as exc:
            backend.discover("abc123")
    assert "secret" not in str(exc.value)
    assert "secret" not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_none_api_key_reads_as_unconfigured(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key=None)
    captured: list[dict] = []

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        captured.append({"headers": headers})
        return _StubResponse(payload={"sandboxes": [], "count": 0})

    monkeypatch.setattr(requests, "get", mock_get)

    backend._provisioner_list()
    assert captured[0]["headers"] == {}


def test_stripped_key_survives_real_transport_header_validation():
    # The transport's own header validation stays in the loop: requests must
    # accept the header and the server must receive the stripped key.
    key = "sk-provisioner-test-4f7c2a91"
    received: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append({name.lower(): value for name, value in self.headers.items()})
            body = b'{"sandboxes": [], "count": 0}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        backend = RemoteSandboxBackend(f"http://127.0.0.1:{server.server_port}", api_key=f"{key}\r\n")
        assert backend.list_running() == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert received and received[0]["x-api-key"] == key


def test_provisioner_list_raises_on_request_exception(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise requests.RequestException("network down")

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="Provisioner list_running failed"):
        backend._provisioner_list()


def test_provisioner_list_raises_when_payload_is_not_dict(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(payload=[{"sandbox_id": "abc", "sandbox_url": "http://k3s:31001"}])

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="non-dict payload"):
        backend._provisioner_list()


def test_provisioner_list_raises_when_sandboxes_is_not_list(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(payload={"sandboxes": {"sandbox_id": "abc"}})

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="non-list sandboxes"):
        backend._provisioner_list()


def test_provisioner_list_raises_when_sandboxes_field_is_missing(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(payload={"count": 0})

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="no sandboxes field"):
        backend._provisioner_list()


def test_provisioner_list_raises_when_json_body_is_invalid(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(json_exc=ValueError("invalid JSON"))

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="Provisioner list_running failed"):
        backend._provisioner_list()


def test_provisioner_list_handles_a_real_requests_json_error(monkeypatch):
    """A real Response.json() raises requests.JSONDecodeError, not a plain ValueError."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    response = requests.Response()
    response.status_code = 200
    response._content = b"not json"
    response.url = "http://provisioner:8002/api/sandboxes"
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: response)

    with pytest.raises(RuntimeError, match="Provisioner list_running failed"):
        backend._provisioner_list()


def test_provisioner_list_raises_when_an_entry_is_unusable(monkeypatch):
    """One malformed sibling must not let a partial list read as complete.

    The usable entry would keep reconciliation going, and the malformed one
    would silently lose its grace timer as if its container had disappeared.
    """
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(
            payload={
                "sandboxes": [
                    {"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"},
                    {"sandbox_id": "missing-url"},
                ],
                "count": 2,
            }
        )

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="missing a usable sandbox_id or sandbox_url"):
        backend._provisioner_list()


def test_provisioner_list_raises_on_non_dict_sandbox_entry(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(
            payload={
                "sandboxes": [
                    {"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"},
                    "bad-entry",
                ],
                "count": 2,
            }
        )

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(RuntimeError, match="entry 1 is not an object"):
        backend._provisioner_list()


@pytest.mark.parametrize(
    ("categories", "expected"),
    [
        ([SkillCategory.LEGACY], True),
        (["legacy"], True),
        ([SkillCategory.CUSTOM], False),
    ],
)
def test_user_should_see_legacy_skills_follows_storage_visibility_rule(monkeypatch, categories, expected):
    class _Storage:
        def load_skills(self, *, enabled_only: bool = False):
            assert enabled_only is False
            return [type("SkillStub", (), {"category": category})() for category in categories]

    monkeypatch.setattr(storage_mod, "get_or_new_user_skill_storage", lambda user_id: _Storage())

    assert storage_mod.user_should_see_legacy_skills("user-1") is expected


@pytest.mark.parametrize("expected_user_id", [None, "owner-1"])
def test_create_delegates_to_provisioner_create(monkeypatch, expected_user_id):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    expected = SandboxInfo(sandbox_id="abc123", sandbox_url="http://k3s:31001")

    def mock_create(
        thread_id: str,
        sandbox_id: str,
        extra_mounts=None,
        *,
        user_id=None,
        skills_container_path="/mnt/skills",
        provision_lark_cli_runtime=False,
        provision_lark_cli_broker=False,
    ):
        assert thread_id == "thread-1"
        assert sandbox_id == "abc123"
        assert extra_mounts == [("/host", "/container", False)]
        assert user_id == expected_user_id
        assert skills_container_path == "/mnt/skills"
        assert provision_lark_cli_runtime is True
        assert provision_lark_cli_broker is False
        return expected

    monkeypatch.setattr(backend, "_provisioner_create", mock_create)

    result = backend.create(
        "thread-1",
        "abc123",
        extra_mounts=[("/host", "/container", False)],
        user_id=expected_user_id,
        provision_lark_cli_runtime=True,
    )
    assert result == expected


def test_provisioner_create_returns_sandbox_info(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda user_id: True)

    def mock_post(url: str, json: dict, timeout: int, headers=None, **_kwargs):
        assert url == "http://provisioner:8002/api/sandboxes"
        assert json == {
            "sandbox_id": "abc123",
            "thread_id": "thread-1",
            "user_id": "test-user-autouse",
            "include_legacy_skills": True,
            "skills_container_path": "/mnt/skills",
            "provision_lark_cli_runtime": False,
            "provision_lark_cli_broker": False,
        }
        assert timeout == 30
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"})

    monkeypatch.setattr(requests, "post", mock_post)

    info = backend._provisioner_create("thread-1", "abc123")
    assert info.sandbox_id == "abc123"
    assert info.sandbox_url == "http://k3s:31001"


@pytest.mark.parametrize(
    "payload",
    [
        ["raw-provisioner-body"],
        "raw-provisioner-body",
        None,
        {"sandbox_id": "abc123", "token": "raw-provisioner-body"},
        {"sandbox_url": "", "token": "raw-provisioner-body"},
        {"sandbox_url": "   ", "token": "raw-provisioner-body"},
        {"sandbox_url": "  http://k3s:31001  ", "token": "raw-provisioner-body"},
        {"sandbox_url": 123, "token": "raw-provisioner-body"},
    ],
)
def test_provisioner_create_rejects_unusable_success_payload(monkeypatch, payload):
    """A 200 with an unusable body may mean the Pod exists: preserve it for ownership-fenced rollback."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: _StubResponse(payload=payload))

    with pytest.raises(SandboxCreationError) as excinfo:
        backend._provisioner_create("thread-1", "abc123")

    assert excinfo.value.info.sandbox_id == "abc123"
    assert excinfo.value.info.sandbox_url == ""
    # The diagnostic names the defect, never the raw payload.
    message = str(excinfo.value)
    assert "abc123" in message
    assert "raw-provisioner-body" not in message


def test_provisioner_create_rejects_unparseable_success_body(monkeypatch):
    """A real HTML 200 body fails through requests' own JSON decoder.

    JSONDecodeError is also a RequestException, so the inner handler must claim
    it before the outer RequestException handler turns a possibly-created
    sandbox into an ordinary RuntimeError.
    """
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    response = requests.Response()
    response.status_code = 200
    response._content = b"<html>gateway error</html>"
    with pytest.raises(requests.exceptions.JSONDecodeError) as decode_error:
        response.json()
    assert isinstance(decode_error.value, requests.RequestException)
    assert isinstance(decode_error.value, ValueError)
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: response)

    with pytest.raises(SandboxCreationError) as excinfo:
        backend._provisioner_create("thread-1", "abc123")

    assert excinfo.value.info.sandbox_id == "abc123"
    assert excinfo.value.info.sandbox_url == ""
    assert "invalid JSON" in str(excinfo.value)
    assert "gateway error" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("payload", "json_exc"),
    [
        ([], None),
        ({"sandbox_url": ""}, None),
        (None, requests.exceptions.JSONDecodeError("Expecting value", "<html>gateway error</html>", 0)),
    ],
    ids=["non-object", "unusable-url", "invalid-json"],
)
def test_provisioner_create_reports_the_success_status_code(monkeypatch, payload, json_exc):
    """The diagnostic names the actual 2xx status on every rejection branch."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    stub = _StubResponse(status_code=202, payload=payload, json_exc=json_exc)
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: stub)

    with pytest.raises(SandboxCreationError) as excinfo:
        backend._provisioner_create("thread-1", "abc123")

    assert "HTTP 202" in str(excinfo.value)


@pytest.mark.parametrize(
    "sandbox_url",
    [
        "http://k3s:not-a-port",
        "http://k3s:99999",
        "http://k3s:0",
        "http:///missing-host",
        "ftp://k3s:31001",
        "k3s:31001",
        "http://host name:31001",
        "http://k3s:31001/v1\nsandbox",
        "http://999.1.1.1:31001",
        "http://xn--a:31001",
        "http://\U0001f600:31001",
        "http://k3s:31001/\ud800",
        "http://%zz:31001",
        "http://.host:31001",
        "http://k3s..:31001",
        "http://a..b:31001",
        "http://" + "a" * 64 + ":31001",
        "http://a%2e%2eb:31001",
    ],
)
def test_provisioner_create_rejects_invalid_sandbox_url(monkeypatch, sandbox_url):
    """An invalid base URL would raise in the readiness probe outside the rollback contract."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: _StubResponse(payload={"sandbox_url": sandbox_url, "token": "raw-provisioner-body"}))

    with pytest.raises(SandboxCreationError) as excinfo:
        backend._provisioner_create("thread-1", "abc123")

    assert excinfo.value.info.sandbox_id == "abc123"
    assert excinfo.value.info.sandbox_url == ""
    assert "invalid sandbox_url" in str(excinfo.value)
    assert "raw-provisioner-body" not in str(excinfo.value)


@pytest.mark.parametrize(
    "sandbox_url",
    [
        "http://sandbox",
        "https://sandbox.example:443",
        "http://[::1]:31001",
        "http://k3s.:31001",
        "HTTP://K3S:31001",
        "http://user:pass@k3s:31001",
        "http://host_name:31001",
    ],
)
def test_provisioner_create_accepts_usable_sandbox_url(monkeypatch, sandbox_url):
    """The stricter host checks must not reject URLs both readiness clients accept."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: _StubResponse(payload={"sandbox_url": sandbox_url}))

    info = backend._provisioner_create("thread-1", "abc123")

    assert info.sandbox_url == sandbox_url


@pytest.mark.parametrize("status_code", [302, 304])
def test_provisioner_create_rejects_unconfirmed_status(monkeypatch, status_code):
    """raise_for_status() accepts 3xx; only a confirmed 2xx may trigger rollback."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: _StubResponse(status_code=status_code, payload={"sandbox_url": "http://k3s:31001"}))

    with pytest.raises(RuntimeError, match=f"HTTP {status_code}") as excinfo:
        backend._provisioner_create("thread-1", "abc123")

    assert not isinstance(excinfo.value, SandboxCreationError)


@pytest.mark.parametrize("reported", [None, False, True])
def test_broker_create_requires_attested_mode(monkeypatch, reported):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    payload = {"sandbox_url": "http://sandbox", "container_id": "pod-generation", "lark_cli_broker": reported}
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: _StubResponse(payload=payload))
    if reported is not True:
        with pytest.raises(RuntimeError, match="broker"):
            backend.create("thread", "sandbox", provision_lark_cli_broker=True)
    else:
        info = backend.create("thread", "sandbox", provision_lark_cli_broker=True)
        assert info.lark_cli_broker is True
        assert info.container_id == "pod-generation"


@pytest.mark.parametrize("status", [409, 503])
def test_create_config_conflict_marker_drops_cached_lark_broker_mode(monkeypatch, status):
    """A marked 409/503 means the provisioner's lark config changed: re-probe next acquire."""
    from deerflow.integrations import lark_cli

    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="test-key")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    cache_key = ("http://provisioner:8002", "test-key")
    stale = lark_cli._LarkBrokerModeCacheEntry(False, time.monotonic())
    monkeypatch.setattr(lark_cli.sandbox_lark_broker_active, "_cache", {cache_key: stale}, raising=False)
    headers = {lark_cli.PROVISIONER_CAPABILITY_REFRESH_HEADER: lark_cli.PROVISIONER_CAPABILITY_REFRESH_LARK_BROKER}
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: _StubResponse(status_code=status, headers=headers))

    with pytest.raises(RuntimeError, match="Provisioner create failed"):
        backend._provisioner_create("thread-1", "abc123", provision_lark_cli_runtime=True)

    assert cache_key not in lark_cli.sandbox_lark_broker_active._cache


def test_create_coordination_conflict_keeps_cached_lark_broker_mode(monkeypatch):
    """A marker-less 409 (capacity / incompatible Pod / terminating) is not a config change."""
    from deerflow.integrations import lark_cli

    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="test-key")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    cache_key = ("http://provisioner:8002", "test-key")
    cached = lark_cli._LarkBrokerModeCacheEntry(False, time.monotonic())
    monkeypatch.setattr(lark_cli.sandbox_lark_broker_active, "_cache", {cache_key: cached}, raising=False)
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: _StubResponse(status_code=409))

    with pytest.raises(RuntimeError, match="Provisioner create failed"):
        backend._provisioner_create("thread-1", "abc123", provision_lark_cli_runtime=True)

    assert lark_cli.sandbox_lark_broker_active._cache.get(cache_key) is cached


def test_create_request_error_without_response_keeps_cached_lark_broker_mode(monkeypatch):
    from deerflow.integrations import lark_cli

    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="test-key")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    cache_key = ("http://provisioner:8002", "test-key")
    cached = lark_cli._LarkBrokerModeCacheEntry(False, time.monotonic())
    monkeypatch.setattr(lark_cli.sandbox_lark_broker_active, "_cache", {cache_key: cached}, raising=False)
    monkeypatch.setattr(requests, "post", Mock(side_effect=requests.ConnectionError("unreachable")))

    with pytest.raises(RuntimeError, match="Provisioner create failed"):
        backend._provisioner_create("thread-1", "abc123", provision_lark_cli_runtime=True)

    assert lark_cli.sandbox_lark_broker_active._cache.get(cache_key) is cached


def test_discovery_reports_actual_broker_mode_and_generation(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(payload=_running_pod(sandbox_id="sandbox", container_id="pod-generation", service_pod_uid="pod-generation", lark_cli_broker=True)))
    info = backend.discover("sandbox")
    assert info.lark_cli_broker is True
    assert info.container_id == "pod-generation"


def test_provisioner_create_forwards_supported_extra_mounts(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda user_id: False)

    def mock_post(url: str, json: dict, timeout: int, headers=None, **_kwargs):
        assert url == "http://provisioner:8002/api/sandboxes"
        assert json["include_legacy_skills"] is False
        assert json["extra_mounts"] == [
            {
                "host_path": "/state/users/alice/skills/integrations",
                "container_path": "/mnt/skills/integrations",
                "read_only": True,
            },
            {
                "host_path": "/state/users/alice/integrations/lark-cli/config",
                "container_path": "/mnt/integrations/lark-cli/config",
                "read_only": False,
            },
        ]
        assert timeout == 30
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"})

    monkeypatch.setattr(requests, "post", mock_post)

    backend._provisioner_create(
        "thread-1",
        "abc123",
        extra_mounts=[
            ("/state/users/alice/threads/thread-1/user-data/workspace", "/mnt/user-data/workspace", False),
            ("/skills", "/mnt/skills", True),
            ("/state/users/alice/skills/integrations", "/mnt/skills/integrations", True),
            ("/state/users/alice/integrations/lark-cli/config", "/mnt/integrations/lark-cli/config", False),
        ],
        user_id="alice",
    )


@pytest.mark.parametrize("subagent_scope", [False, True])
def test_provisioner_create_forwards_custom_skills_root_and_all_policy_mounts(monkeypatch, subagent_scope):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(
        remote_backend_mod,
        "user_should_see_legacy_skills",
        lambda user_id: False,
    )
    captured: dict = {}

    def mock_post(url: str, json: dict, timeout: int, headers=None, **_kwargs):
        captured.update(json)
        return _StubResponse(
            payload={
                "sandbox_id": "abc123",
                "sandbox_url": "http://k3s:31001",
            }
        )

    monkeypatch.setattr(requests, "post", mock_post)
    categories = ("public", "custom", "legacy", "integrations")
    thread_id = "thread-1"
    scope = SkillSandboxScope(thread_id, {"specialist"}) if subagent_scope else thread_id
    projection_root = f"subagent_skills_views/{scope}" if subagent_scope else "skills_view"

    backend._provisioner_create(
        scope,
        "abc123",
        extra_mounts=[
            (
                f"/state/users/alice/threads/thread-1/{projection_root}/{category}",
                f"/custom-skills/{category}",
                True,
            )
            for category in categories
        ],
        user_id="alice",
        skills_container_path="/custom-skills",
    )

    assert captured["thread_id"] == thread_id
    assert captured["skills_container_path"] == "/custom-skills"
    assert {mount["container_path"]: mount["host_path"] for mount in captured["extra_mounts"]} == {f"/custom-skills/{category}": f"/state/users/alice/threads/thread-1/{projection_root}/{category}" for category in categories}


def test_provisioner_create_strips_runtime_mount_when_init_container_enabled(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda user_id: False)

    captured: dict = {}

    def mock_post(url: str, json: dict, timeout: int, headers=None, **_kwargs):
        captured.update(json)
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001", "lark_cli_broker": False})

    monkeypatch.setattr(requests, "post", mock_post)

    backend._provisioner_create(
        "thread-1",
        "abc123",
        extra_mounts=[
            ("/state/users/alice/integrations/lark-cli/config", "/mnt/integrations/lark-cli/config", False),
            ("/state/users/alice/integrations/lark-cli/data", "/mnt/integrations/lark-cli/data", False),
            ("/state/integrations/lark-cli/sandbox-cli", "/mnt/integrations/lark-cli/runtime", True),
        ],
        user_id="alice",
        provision_lark_cli_runtime=True,
    )

    assert captured["provision_lark_cli_runtime"] is True
    container_paths = {mount["container_path"] for mount in captured["extra_mounts"]}
    # The init container supplies the runtime, so its mount is dropped, but the
    # per-user credential mounts are still forwarded.
    assert "/mnt/integrations/lark-cli/runtime" not in container_paths
    assert "/mnt/integrations/lark-cli/config" in container_paths
    assert "/mnt/integrations/lark-cli/data" in container_paths


def test_provisioner_create_keeps_runtime_mount_when_init_container_disabled(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda user_id: False)

    captured: dict = {}

    def mock_post(url: str, json: dict, timeout: int, headers=None, **_kwargs):
        captured.update(json)
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"})

    monkeypatch.setattr(requests, "post", mock_post)

    backend._provisioner_create(
        "thread-1",
        "abc123",
        extra_mounts=[
            ("/state/integrations/lark-cli/sandbox-cli", "/mnt/integrations/lark-cli/runtime", True),
        ],
        user_id="alice",
        provision_lark_cli_runtime=False,
    )

    assert captured["provision_lark_cli_runtime"] is False
    container_paths = {mount["container_path"] for mount in captured["extra_mounts"]}
    assert "/mnt/integrations/lark-cli/runtime" in container_paths


def test_provisioner_create_accepts_anonymous_thread_id(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda user_id: False)

    def mock_post(url: str, json: dict, timeout: int, headers=None, **_kwargs):
        assert url == "http://provisioner:8002/api/sandboxes"
        assert json == {
            "sandbox_id": "anon123",
            "thread_id": None,
            "user_id": "test-user-autouse",
            "include_legacy_skills": False,
            "skills_container_path": "/mnt/skills",
            "provision_lark_cli_runtime": False,
            "provision_lark_cli_broker": False,
        }
        assert timeout == 30
        return _StubResponse(payload={"sandbox_id": "anon123", "sandbox_url": "http://k3s:31002"})

    monkeypatch.setattr(requests, "post", mock_post)

    info = backend.create(None, "anon123")
    assert info.sandbox_id == "anon123"
    assert info.sandbox_url == "http://k3s:31002"


def test_provisioner_create_raises_runtime_error_on_request_exception(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda user_id: False)

    def mock_post(url: str, json: dict, timeout: int, headers=None, **_kwargs):
        raise requests.RequestException("boom")

    monkeypatch.setattr(requests, "post", mock_post)

    with pytest.raises(RuntimeError, match="Provisioner create failed"):
        backend._provisioner_create("thread-1", "abc123")


def test_destroy_delegates_to_provisioner_destroy(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    called: list[str] = []

    def mock_destroy(sandbox_id: str):
        called.append(sandbox_id)

    monkeypatch.setattr(backend, "_provisioner_destroy", mock_destroy)

    backend.destroy(SandboxInfo(sandbox_id="abc123", sandbox_url="http://k3s:31001"))
    assert called == ["abc123"]


def test_provisioner_destroy_calls_delete(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_delete(url: str, timeout: int, headers=None, allow_redirects=None):
        assert url == "http://provisioner:8002/api/sandboxes/abc123"
        assert timeout == 15
        assert allow_redirects is False
        return _StubResponse(status_code=200)

    monkeypatch.setattr(requests, "delete", mock_delete)

    backend._provisioner_destroy("abc123")


@pytest.mark.parametrize("status_code", [302, 304], ids=["redirect", "not-modified"])
def test_provisioner_destroy_rejects_unconfirmed_status(monkeypatch, status_code):
    """A 3xx from a redirected request is not a confirmed destroy."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "delete", lambda *_args, **_kwargs: _StubResponse(status_code=status_code))

    with pytest.raises(RuntimeError, match=f"unconfirmed HTTP {status_code}"):
        backend._provisioner_destroy("abc123")


@pytest.mark.parametrize("status_code", [204, 206])
def test_provisioner_destroy_accepts_confirmed_2xx(monkeypatch, status_code):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "delete", lambda *_args, **_kwargs: _StubResponse(status_code=status_code))

    backend._provisioner_destroy("abc123")


def test_provisioner_destroy_propagates_request_exception(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_delete(url: str, timeout: int, headers=None, **_kwargs):
        raise requests.RequestException("network down")

    monkeypatch.setattr(requests, "delete", mock_delete)

    with pytest.raises(RuntimeError, match="destroy failed"):
        backend._provisioner_destroy("abc123")


def test_is_alive_delegates_to_provisioner_is_alive(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_is_alive(sandbox_id: str):
        assert sandbox_id == "abc123"
        return True

    monkeypatch.setattr(backend, "_provisioner_is_alive", mock_is_alive)

    alive = backend.is_alive(SandboxInfo(sandbox_id="abc123", sandbox_url="http://k3s:31001"))
    assert alive is True


@pytest.mark.parametrize(
    ("payload", "alive"),
    [
        ({"status": "Running"}, True),
        ({"status": "Running", "sandbox_crash_looping": True}, False),
        ({"status": "Unknown", "sandbox_crash_looping": True}, None),
        ({"status": "Failed"}, False),
        ({"status": "Succeeded"}, False),
    ],
)
def test_provisioner_distinguishes_failed_and_indeterminate_health(monkeypatch, payload, alive):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(payload=payload))

    assert backend._provisioner_is_alive("abc123") is alive


def test_provisioner_health_rejects_a_redirected_status(monkeypatch):
    """A redirect is not a 2xx status and must not parse as a healthy Pod."""
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(status_code=302))

    with pytest.raises(RuntimeError, match="Provisioner health check failed for abc123: HTTP 302"):
        backend._provisioner_is_alive("abc123")


@pytest.mark.parametrize("phase", ["Pending", "Terminating"])
def test_provisioner_defers_reuse_of_non_serving_pod(monkeypatch, phase):
    from deerflow.sandbox.exceptions import SandboxRecoveryDeferredError

    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(payload={"status": phase}))
    with pytest.raises(SandboxRecoveryDeferredError, match=phase.lower()):
        backend.is_alive(SandboxInfo("abc123", "http://sandbox"))


@pytest.mark.parametrize("status", [302, 304], ids=["redirect", "not-modified"])
def test_generation_delete_rejects_unconfirmed_status(monkeypatch, status):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "delete", lambda *_args, **_kwargs: _StubResponse(status_code=status))

    with pytest.raises(RuntimeError, match=f"unconfirmed HTTP {status}"):
        backend.destroy_generation(SandboxInfo("abc123", "http://sandbox", container_id="pod-uid"))


@pytest.mark.parametrize("status_code", [204, 206])
def test_generation_delete_accepts_confirmed_2xx(monkeypatch, status_code):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "delete", lambda *_args, **_kwargs: _StubResponse(status_code=status_code))

    backend.destroy_generation(SandboxInfo("abc123", "http://sandbox", container_id="pod-uid"))


@pytest.mark.parametrize("status", [404, 409])
def test_generation_delete_does_not_fall_back_to_name_only(monkeypatch, status):
    from deerflow.sandbox.exceptions import SandboxRecoveryDeferredError

    backend = RemoteSandboxBackend("http://provisioner:8002")
    delete = Mock(return_value=_StubResponse(status_code=status))
    monkeypatch.setattr(requests, "delete", delete)

    with pytest.raises(SandboxRecoveryDeferredError):
        backend.destroy_generation(SandboxInfo("abc123", "http://sandbox", container_id="pod-uid"))
    delete.assert_called_once_with("http://provisioner:8002/api/sandboxes/abc123/recovery", params={"pod_uid": "pod-uid"}, headers=backend._auth_headers(), timeout=15, allow_redirects=False)


@pytest.mark.parametrize("pod_exists", [False, True], ids=["pod-missing", "service-missing"])
def test_provisioner_verifies_pod_absence_after_status_404(monkeypatch, pod_exists):
    from deerflow.sandbox.exceptions import SandboxRecoveryDeferredError

    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        if url.endswith("/presence"):
            return _StubResponse(payload={"sandbox_id": "abc123", "exists": pod_exists})
        return _StubResponse(status_code=404)

    monkeypatch.setattr(requests, "get", mock_get)
    if pod_exists:
        with pytest.raises(SandboxRecoveryDeferredError, match="no ready Service"):
            backend._provisioner_is_alive("abc123")
    else:
        assert backend._provisioner_is_alive("abc123") is False


@pytest.mark.parametrize("exists, generation, removed", [(True, "pod-a", False), (False, None, True), (True, "pod-b", True), (True, None, False)], ids=["still-present", "removed", "replaced", "unverified"])
def test_wait_for_pod_removal_verifies_presence_across_polls(monkeypatch, exists, generation, removed):
    from deerflow.community.aio_sandbox import remote_backend

    backend = RemoteSandboxBackend("http://provisioner:8002")
    presence = iter(
        (
            {"sandbox_id": "abc123", "exists": True, "container_id": "pod-a"},
            {"sandbox_id": "abc123", "exists": exists, "container_id": generation},
        )
    )
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: _StubResponse(payload=next(presence)))
    time_values = iter((0.0, 0.0, 0.5))
    sleep = Mock()
    monkeypatch.setattr(remote_backend, "time", SimpleNamespace(monotonic=lambda: next(time_values), sleep=sleep))

    assert backend.wait_for_pod_removal("abc123", expected_uid="pod-a", timeout=0.5) is removed
    sleep.assert_called_once_with(0.5)


@pytest.mark.parametrize("uid", [None, "", "  "])
def test_wait_for_pod_removal_requires_an_expected_generation(monkeypatch, uid):
    request = Mock(side_effect=AssertionError("an unverified generation must not authorize polling"))
    monkeypatch.setattr(requests, "get", request)

    with pytest.raises(ValueError, match="Pod UID"):
        RemoteSandboxBackend("http://provisioner:8002").wait_for_pod_removal("abc123", expected_uid=uid)

    request.assert_not_called()


@pytest.mark.parametrize(
    ("phase", "generation", "crash_loop", "expected"),
    [
        ("Running", "uid", False, "ready"),
        ("Running", "uid", True, "stopped"),
        ("Running", "successor", True, "replaced"),
        ("Failed", "uid", False, "stopped"),
        ("Succeeded", "uid", False, "stopped"),
        ("Unknown", "uid", True, "unknown"),
        ("Terminating", "uid", False, "unknown"),
        ("Running", None, False, "unknown"),
        ("Failed", "successor", False, "replaced"),
    ],
)
def test_probe_compares_pod_generation_and_phase_before_contacting_endpoint(monkeypatch, phase, generation, crash_loop, expected):
    backend = RemoteSandboxBackend("http://provisioner")
    info = SandboxInfo("box", "http://sandbox", container_id="uid")
    payload = {"status": phase, "container_id": generation, "sandbox_url": info.sandbox_url, "sandbox_id": "box", "sandbox_crash_looping": crash_loop}
    monkeypatch.setattr(requests, "get", lambda *a, **kw: _StubResponse(payload=payload))
    endpoint = Mock(return_value="ready")
    monkeypatch.setattr(remote_backend_mod, "probe_endpoint", endpoint)
    assert backend.probe_instance(info) == expected
    assert endpoint.call_count == (1 if expected == "ready" else 0)


@pytest.mark.parametrize(("pod", "expected"), [(None, "gone"), ("uid", "unknown"), ("successor", "replaced")])
def test_service_404_recovery_inspects_pod_presence(monkeypatch, pod, expected):
    backend = RemoteSandboxBackend("http://provisioner")
    info = SandboxInfo("box", "http://sandbox", container_id="uid")

    def get(url, **kwargs):
        if url.endswith("/presence"):
            return _StubResponse(payload={"sandbox_id": "box", "exists": pod is not None, "container_id": pod})
        return _StubResponse(status_code=404)

    monkeypatch.setattr(requests, "get", get)
    assert backend.probe_instance(info) == expected


def test_provisioner_is_alive_raises_on_request_exception(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise requests.RequestException("boom")

    monkeypatch.setattr(requests, "get", mock_get)
    with pytest.raises(RuntimeError, match="Provisioner health check failed for abc123"):
        backend._provisioner_is_alive("abc123")


def test_provisioner_is_alive_raises_on_server_error_without_upstream_body(monkeypatch):
    # _check_tracked_sandbox_alive logs this error, so an upstream body that
    # echoes headers or proxy diagnostics would bypass the transport redaction.
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key="secret")
    upstream_body = "unavailable; X-API-Key: secret"

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        response = _StubResponse(status_code=503)
        response.text = upstream_body
        return response

    monkeypatch.setattr(requests, "get", mock_get)
    with pytest.raises(RuntimeError, match="Provisioner health check failed for abc123: HTTP 503") as excinfo:
        backend._provisioner_is_alive("abc123")
    assert upstream_body not in str(excinfo.value)
    assert "secret" not in str(excinfo.value)


def test_discover_delegates_to_provisioner_discover(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    expected = SandboxInfo(sandbox_id="abc123", sandbox_url="http://k3s:31001")

    def mock_discover(sandbox_id: str):
        assert sandbox_id == "abc123"
        return expected

    monkeypatch.setattr(backend, "_provisioner_discover", mock_discover)

    result = backend.discover("abc123")
    assert result == expected


@pytest.fixture
def remote_http(monkeypatch):
    state = SimpleNamespace(responses=[], requests=[])

    def send(adapter, request, **kwargs):
        state.requests.append(request)
        assert state.responses, (request.method, request.url)
        expected_url, status_code, payload = state.responses.pop(0)
        assert request.method == "GET"
        assert request.url == expected_url
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = status_code
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return state


def _running_pod(**changes):
    payload = {
        "sandbox_id": "abc123",
        "sandbox_url": "http://k3s:31001",
        "container_id": "pod-a",
        "service_pod_uid": "pod-a",
        "status": "Running",
        "pod_ready": True,
        "sandbox_crash_looping": False,
        "lark_cli_broker": False,
    }
    return {**payload, **changes}


@pytest.mark.parametrize(
    "change, expected_fields",
    [
        ("unchanged", set()),
        ("absent", {"presence"}),
        ("generation", {"generation"}),
        ("url", {"sandbox_url"}),
        ("broker", {"lark_cli_broker"}),
        ("replacement", {"requires_replacement"}),
        ("failed-successor", {"generation", "requires_replacement"}),
    ],
)
def test_cold_recheck_logs_changed_fields_without_snapshot_values(remote_http, caplog, change, expected_fields):
    api_key = "private-provisioner-key"
    expected_uid = "private-expected-generation"
    observed_uid = "private-observed-generation"
    expected_url = "http://private-expected-host.test:31001"
    observed_url = "http://private-observed-host.test:31002"
    initial = _running_pod(container_id=expected_uid, service_pod_uid=expected_uid, sandbox_url=expected_url)
    current = dict(initial)
    if change in {"generation", "failed-successor"}:
        current.update(container_id=observed_uid, service_pod_uid=observed_uid)
    if change in {"replacement", "failed-successor"}:
        current.update(status="Failed", pod_ready=False)
    if change == "url":
        current["sandbox_url"] = observed_url
    if change == "broker":
        current["lark_cli_broker"] = True
    status_url = "http://provisioner:8002/api/sandboxes/abc123"
    remote_http.responses = [(status_url, 200, initial), (f"{expected_url}/v1/sandbox", 200, {})]
    if change == "absent":
        remote_http.responses.extend([(status_url, 404, {}), (f"{status_url}/presence", 200, {"sandbox_id": "abc123", "exists": False})])
    else:
        remote_http.responses.append((status_url, 200, current))
    caplog.set_level(logging.DEBUG, logger=remote_backend_mod.__name__)
    backend = RemoteSandboxBackend("http://provisioner:8002", api_key=api_key)
    candidate = backend.discover("abc123")
    assert candidate is not None
    backend.probe_discovered(candidate)

    if expected_fields:
        with pytest.raises(SandboxRecoveryDeferredError, match="changed during the readiness probe"):
            backend.recheck_discovered(candidate)
    else:
        backend.recheck_discovered(candidate)

    records = [record for record in caplog.records if record.name == remote_backend_mod.__name__]
    if expected_fields:
        assert len(records) == 1
        assert records[0].levelno == logging.DEBUG
        assert records[0].args[0] == "abc123"
        assert set(records[0].args[1]) == expected_fields
    else:
        assert records == []
    assert remote_http.responses == []
    assert "X-API-Key" not in remote_http.requests[1].headers
    for sensitive in (api_key, expected_uid, observed_uid, expected_url, observed_url):
        assert sensitive not in caplog.text


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "Pending"},
        {"status": "Terminating"},
        {"status": "Unknown"},
        {"pod_ready": False},
        {"pod_ready": "true"},
        {"container_id": None},
        {"sandbox_id": "different"},
        {"service_pod_uid": "previous"},
        {"service_pod_uid": None},
        {"sandbox_url": "http://sandbox:99999"},
        {"sandbox_url": "http://user:password@sandbox"},
        {"sandbox_url": "http://sandbox/other?query=1"},
    ],
)
def test_discovery_defers_unverified_pods(monkeypatch, changes):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *a, **kw: _StubResponse(payload=_running_pod(**changes)))

    with pytest.raises(SandboxRecoveryDeferredError):
        backend.discover("abc123")


@pytest.mark.parametrize(
    "missing, changes, diagnostic",
    [
        ("pod_ready", {}, "upgrade the provisioner before the Gateway"),
        ("service_pod_uid", {}, "upgrade the provisioner before the Gateway"),
        (None, {"service_pod_uid": None}, "Service binding is unverified"),
        (None, {"service_pod_uid": "previous"}, "Service binding is unverified"),
        (None, {"container_id": None}, "Pod identity is unverified"),
        (None, {"pod_ready": False}, "Pod is not ready"),
        pytest.param("pod_ready", {"status": "Pending"}, "upgrade the provisioner before the Gateway", id="pending-missing-ready"),
        pytest.param("service_pod_uid", {"status": "Pending"}, "upgrade the provisioner before the Gateway", id="pending-missing-binding"),
        pytest.param("pod_ready", {"status": "Terminating"}, "upgrade the provisioner before the Gateway", id="terminating-missing-ready"),
        pytest.param("service_pod_uid", {"status": "Terminating"}, "upgrade the provisioner before the Gateway", id="terminating-missing-binding"),
        pytest.param("pod_ready", {"status": "Unknown"}, "upgrade the provisioner before the Gateway", id="unknown-missing-ready"),
        pytest.param("service_pod_uid", {"status": "Unknown"}, "upgrade the provisioner before the Gateway", id="unknown-missing-binding"),
        pytest.param(("pod_ready", "service_pod_uid"), {"status": "Pending"}, "upgrade the provisioner before the Gateway", id="pending-missing-both"),
        pytest.param(None, {"status": "Pending"}, "the Pod is not running", id="pending-current-provisioner"),
        pytest.param(None, {"status": "Terminating"}, "the Pod is not running", id="terminating-current-provisioner"),
    ],
)
def test_discovery_distinguishes_upgrade_binding_and_readiness_diagnostics(remote_http, missing, changes, diagnostic):
    payload = _running_pod(**changes)
    missing_fields = (missing,) if isinstance(missing, str) else missing or ()
    for field in missing_fields:
        del payload[field]
    remote_http.responses = [("http://provisioner:8002/api/sandboxes/abc123", 200, payload)]

    with pytest.raises(SandboxRecoveryDeferredError) as error:
        RemoteSandboxBackend("http://provisioner:8002").discover("abc123")

    assert diagnostic in str(error.value)
    if missing_fields:
        for field in missing_fields:
            assert field in str(error.value)
    else:
        assert "upgrade" not in str(error.value)
        if diagnostic == "Service binding is unverified":
            assert "creation-time Pod UID" in str(error.value)
            assert "operator-coordinated replacement" in str(error.value)
    assert remote_http.responses == []
    assert len(remote_http.requests) == 1


@pytest.mark.parametrize("response", [_StubResponse(status_code=503), _StubResponse(status_code=302), _StubResponse(payload=[]), _StubResponse(json_exc=ValueError("invalid JSON"))])
def test_discovery_does_not_treat_status_errors_as_absence(monkeypatch, response):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *a, **kw: response)

    with pytest.raises(SandboxRecoveryDeferredError):
        backend.discover("abc123")


@pytest.mark.parametrize("exists", [True, False, None])
def test_provisioner_discover_requires_confirmed_absence_on_404(monkeypatch, exists):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def get(url, **kwargs):
        if not url.endswith("/presence") or exists is None:
            return _StubResponse(status_code=404)
        return _StubResponse(payload={"sandbox_id": "abc123", "exists": exists, "container_id": "pod-a" if exists else None})

    monkeypatch.setattr(requests, "get", get)
    if exists is False:
        assert backend.discover("abc123") is None
    else:
        with pytest.raises(SandboxRecoveryDeferredError):
            backend.discover("abc123")


def test_provisioner_discover_defers_on_redirect(monkeypatch, caplog):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(requests, "get", lambda *_args, **_kwargs: _StubResponse(status_code=302))

    with caplog.at_level(logging.DEBUG, logger="deerflow.community.aio_sandbox.remote_backend"):
        with pytest.raises(SandboxRecoveryDeferredError, match="could not verify Pod status or presence"):
            backend._provisioner_discover("abc123")

    assert "HTTP 302" in caplog.text


def test_provisioner_discover_returns_info_on_success(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(payload=_running_pod())

    monkeypatch.setattr(requests, "get", mock_get)

    info = backend.discover("abc123")
    assert info is not None
    assert info.sandbox_id == "abc123"
    assert info.sandbox_url == "http://k3s:31001"


@pytest.mark.parametrize("field", ["max_shell_sessions", "max_bash_sessions"])
@pytest.mark.parametrize("value", [None, True, 0, -1, 1.5, "10", "missing"])
def test_cold_capacity_requires_positive_integers(remote_http, field, value):
    payload = _running_pod(max_shell_sessions=10, max_bash_sessions=50)
    if value == "missing":
        del payload[field]
    else:
        payload[field] = value
    remote_http.responses = [("http://provisioner:8002/api/sandboxes/abc123", 200, payload)]
    backend = RemoteSandboxBackend("http://provisioner:8002", required_shell_sessions=5, max_bash_sessions=50)
    with pytest.raises(SandboxRecoveryDeferredError, match=field) as exc:
        backend.discover("abc123")
    assert exc.value.details["retryable"] is True
    assert remote_http.responses == []


def test_provisioner_discover_marks_insufficient_shell_capacity_for_replacement(monkeypatch):
    backend = RemoteSandboxBackend(
        "http://provisioner:8002",
        max_shell_sessions=13,
    )

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        return _StubResponse(payload=_running_pod(max_shell_sessions=10))

    monkeypatch.setattr(requests, "get", mock_get)

    info = backend.discover("abc123")

    assert info is not None
    assert info.requires_replacement is True


def test_provisioner_create_reports_version_skew_when_capacity_is_missing(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002", max_shell_sessions=13)
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)

    def mock_post(url: str, *, json: dict, headers=None, timeout: int, **_kwargs):
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"})

    monkeypatch.setattr(requests, "post", mock_post)

    with pytest.raises(RuntimeError, match="version skew"):
        backend._provisioner_create(None, "abc123")


@pytest.mark.parametrize("reported_capacity", [4, 9, 13, None])
def test_create_checks_runtime_minimum_without_sending_image_override(monkeypatch, reported_capacity):
    backend = RemoteSandboxBackend("http://provisioner:8002", required_shell_sessions=9)
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)

    def post(_url, *, json, **_kwargs):
        assert "max_shell_sessions" not in json
        payload = {"sandbox_url": "http://sandbox:8080"}
        if reported_capacity is not None:
            payload["max_shell_sessions"] = reported_capacity
        return _StubResponse(payload=payload)

    monkeypatch.setattr(requests, "post", post)
    if reported_capacity == 4:
        with pytest.raises(RuntimeError, match="insufficient shell-session capacity"):
            backend.create("thread-a", "example")
    else:
        # A legacy provisioner without metadata retains the known image default.
        assert backend.create("thread-a", "example").sandbox_url == "http://sandbox:8080"


def test_provisioner_discover_defers_on_request_exception(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")

    def mock_get(url: str, timeout: int, headers=None, **_kwargs):
        raise requests.RequestException("boom")

    monkeypatch.setattr(requests, "get", mock_get)

    with pytest.raises(SandboxRecoveryDeferredError):
        backend.discover("abc123")


def test_provisioner_create_forwards_sandbox_environment(monkeypatch):
    backend = RemoteSandboxBackend(
        "http://provisioner:8002",
        environment={"DISABLE_JUPYTER": "true", "DISABLE_CODE_SERVER": "true"},
    )
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    seen = {}

    def mock_post(url, json, timeout, headers=None, **_kwargs):
        seen.update(json)
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"})

    monkeypatch.setattr(requests, "post", mock_post)

    backend._provisioner_create("thread-1", "abc123")
    assert seen["environment"] == {"DISABLE_JUPYTER": "true", "DISABLE_CODE_SERVER": "true"}


def test_provisioner_create_leaves_owned_settings_to_dedicated_fields(monkeypatch):
    """Dropped capacity keys must not eat the operator's entry budget."""
    operator = {f"OPERATOR_{index}": "true" for index in range(32)}
    backend = RemoteSandboxBackend(
        "http://provisioner:8002",
        max_shell_sessions=13,
        max_bash_sessions=50,
        environment={
            **operator,
            "AIO_BASH_MAX_SESSIONS": "50",
            "MAX_SHELL_SESSIONS": "13",
            "DEERFLOW_LARK_BROKER_URL": "http://spoofed",
        },
    )
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    seen = {}

    def mock_post(url, json, timeout, headers=None, **_kwargs):
        seen.update(json)
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001", "max_shell_sessions": 13, "max_bash_sessions": 50})

    monkeypatch.setattr(requests, "post", mock_post)

    backend._provisioner_create("thread-1", "abc123")
    assert seen["environment"] == operator
    assert (seen["max_shell_sessions"], seen["max_bash_sessions"]) == (13, 50)


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        ({f"OPERATOR_{index}": "true" for index in range(33)}, "carries 33 entries"),
        ({"DISABLE JUPYTER": "true"}, "must match"),
        ({"DISABLE_VNC": "x" * 1025}, "exceeds 1024 characters"),
        ({"DISABLE_VNC": "true\x00"}, "NUL byte"),
    ],
)
def test_provisioner_backend_rejects_a_map_the_provisioner_would_refuse(environment, message):
    """A config the provisioner rejects must fail where the operator set it, not on first create."""
    with pytest.raises(ValueError, match=message):
        RemoteSandboxBackend("http://provisioner:8002", environment=environment)


def test_provisioner_backend_counts_entries_the_provisioner_owns_out(monkeypatch):
    """Owned keys never reach the provisioner, so they cannot push a valid map over its limit."""
    operator = {f"OPERATOR_{index}": "true" for index in range(32)}
    backend = RemoteSandboxBackend(
        "http://provisioner:8002",
        environment={**operator, "AIO_BASH_MAX_SESSIONS": "50", "MAX_SHELL_SESSIONS": "13"},
    )
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    seen = {}

    def mock_post(url, json, timeout, headers=None, **_kwargs):
        seen.update(json)
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001", "max_shell_sessions": 13, "max_bash_sessions": 50})

    monkeypatch.setattr(requests, "post", mock_post)

    backend._provisioner_create("thread-1", "abc123")
    assert seen["environment"] == operator


def test_provisioner_create_omits_environment_when_unconfigured(monkeypatch):
    backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(remote_backend_mod, "user_should_see_legacy_skills", lambda _user_id: False)
    seen = {}

    def mock_post(url, json, timeout, headers=None, **_kwargs):
        seen.update(json)
        return _StubResponse(payload={"sandbox_id": "abc123", "sandbox_url": "http://k3s:31001"})

    monkeypatch.setattr(requests, "post", mock_post)

    backend._provisioner_create("thread-1", "abc123")
    assert "environment" not in seen
