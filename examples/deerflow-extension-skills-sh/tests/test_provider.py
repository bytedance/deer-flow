from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import pytest
from deerflow_extension_api import SkillSourceProviderError, SkillSourceRef

from deerflow_extension_skills_sh import SkillsShProvider
from deerflow_extension_skills_sh import provider as provider_module

REFERENCE = SkillSourceRef(source="owner/repo", slug="skill")


class FakeResponse:
    def __init__(self, status_code: int = 200, chunks: Sequence[bytes] = (), headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.chunks = chunks
        self.headers = headers or {}

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk


class FakeStream:
    def __init__(self, response: FakeResponse, error: BaseException | None) -> None:
        self.response = response
        self.error = error

    async def __aenter__(self) -> FakeResponse:
        if self.error is not None:
            raise self.error
        return self.response

    async def __aexit__(self, *args: Any) -> None:
        return None


class FakeClient:
    def __init__(self, response: FakeResponse, error: BaseException | None = None) -> None:
        self.response = response
        self.error = error
        self.kwargs: dict[str, Any] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> FakeClient:
        self.entered += 1
        return self

    async def __aexit__(self, *args: Any) -> None:
        self.exited += 1

    def stream(self, method: str, url: str, *, headers: dict[str, str]) -> FakeStream:
        self.requests.append((method, url, headers))
        return FakeStream(self.response, self.error)


def install_client(monkeypatch: pytest.MonkeyPatch, response: FakeResponse, error: BaseException | None = None) -> FakeClient:
    client = FakeClient(response, error)

    def factory(**kwargs: Any) -> FakeClient:
        client.kwargs = kwargs
        return client

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", factory)
    return client


def payload() -> dict[str, Any]:
    return {
        "source": "owner/repo",
        "slug": "skill",
        "id": "owner/repo/skill",
        "hash": "upstream-sha",
        "files": [{"path": "SKILL.md", "contents": "# Skill\n\nUnicode: 雪\n"}],
    }


_DEFAULT_PAYLOAD = object()


def encoded_payload(value: Any = _DEFAULT_PAYLOAD) -> bytes:
    return json.dumps(payload() if value is _DEFAULT_PAYLOAD else value).encode("utf-8")


async def test_token_is_trimmed_and_reread_for_availability_and_each_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    client = install_client(monkeypatch, FakeResponse(chunks=[encoded_payload()]))
    source = SkillsShProvider()
    monkeypatch.delenv("VERCEL_OIDC_TOKEN", raising=False)
    assert not source.is_available()

    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "   ")
    assert not source.is_available()
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", " first-token \n")
    assert source.is_available()
    await source.fetch_snapshot(REFERENCE)
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "\tsecond-token  ")
    await source.fetch_snapshot(REFERENCE)

    assert [request[2]["Authorization"] for request in client.requests] == ["Bearer first-token", "Bearer second-token"]


async def test_missing_token_fails_before_client_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VERCEL_OIDC_TOKEN", raising=False)

    def unexpected_client(**kwargs: Any) -> None:
        raise AssertionError("client must not be created without a credential")

    monkeypatch.setattr(provider_module.httpx, "AsyncClient", unexpected_client)
    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert (caught.value.status_code, caught.value.code) == (503, "skill_source_not_configured")


async def test_fixed_url_quoting_headers_and_client_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", " token ")
    reference = SkillSourceRef(source="owner name/re#po", slug="skill?name?x")
    value = {
        "source": reference.source,
        "slug": reference.slug,
        "id": reference.id,
        "hash": None,
        "files": [{"path": "SKILL.md", "contents": "ok"}],
    }
    client = install_client(monkeypatch, FakeResponse(chunks=[encoded_payload(value)]))

    snapshot = await SkillsShProvider().fetch_snapshot(reference)

    method, url, headers = client.requests[0]
    assert method == "GET"
    assert url == "https://skills.sh/api/v1/skills/owner%20name/re%23po/skill%3Fname%3Fx"
    assert snapshot.source_url == "https://skills.sh/owner%20name/re%23po/skill%3Fname%3Fx"
    assert headers == {"Authorization": "Bearer token", "Accept": "application/json", "Accept-Encoding": "identity"}
    assert client.kwargs["trust_env"] is False
    assert client.kwargs["follow_redirects"] is False
    timeout = client.kwargs["timeout"]
    assert timeout.connect == 3.0
    assert timeout.read == timeout.write == timeout.pool == 15.0
    assert (client.entered, client.exited) == (1, 1)


async def test_json_decoding_runs_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    install_client(monkeypatch, FakeResponse(chunks=[b'{"source":', encoded_payload()[10:]]))
    original_to_thread = asyncio.to_thread
    calls: list[tuple[Any, tuple[Any, ...]]] = []

    async def recording_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append((func, args))
        return await original_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(provider_module.asyncio, "to_thread", recording_to_thread)
    snapshot = await SkillsShProvider().fetch_snapshot(REFERENCE)

    decode_calls = [call for call in calls if call[0] is json.loads]
    assert len(decode_calls) == 1
    assert isinstance(decode_calls[0][1][0], bytes)
    assert snapshot.files[0].content.startswith(b"# Skill")


@pytest.mark.parametrize(
    ("status_code", "expected_status", "expected_code"),
    [
        (401, 503, "skill_source_auth_failed"),
        (403, 503, "skill_source_auth_failed"),
        (404, 404, "skill_source_not_found"),
        (500, 503, "skill_source_unavailable"),
        (201, 503, "skill_source_unavailable"),
        (302, 503, "skill_source_unavailable"),
    ],
)
async def test_status_error_mappings(monkeypatch: pytest.MonkeyPatch, status_code: int, expected_status: int, expected_code: str) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    client = install_client(monkeypatch, FakeResponse(status_code=status_code))

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert (caught.value.status_code, caught.value.code) == (expected_status, expected_code)
    assert client.exited == 1


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (" 17 ", "17"),
        ("Wed, 21 Oct 2015 07:28:00 GMT", "Wed, 21 Oct 2015 07:28:00 GMT"),
        ("-1", None),
        ("1.5", None),
        ("１２", None),
        ("Wed, 21 Oct 2015 07:28:00", None),
        ("not-a-date", None),
        ("", None),
        (None, None),
    ],
)
async def test_rate_limit_validates_retry_after(monkeypatch: pytest.MonkeyPatch, header: str | None, expected: str | None) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    headers = {} if header is None else {"retry-after": header}
    install_client(monkeypatch, FakeResponse(status_code=429, headers=headers))

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert (caught.value.status_code, caught.value.code, caught.value.retry_after) == (429, "skill_source_rate_limited", expected)


@pytest.mark.parametrize("error", [httpx.ConnectError("connect"), httpx.ReadTimeout("read"), TimeoutError("deadline")])
async def test_network_and_timeout_errors_map_to_unavailable(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    install_client(monkeypatch, FakeResponse(), error=error)

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert (caught.value.status_code, caught.value.code) == (503, "skill_source_unavailable")
    assert caught.value.__cause__ is error


async def test_streamed_response_cap_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    chunks = [b"x" * provider_module._RESPONSE_MAX_BYTES, b"x"]
    install_client(monkeypatch, FakeResponse(chunks=chunks))

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert (caught.value.status_code, caught.value.code) == (422, "skill_source_snapshot_unusable")
    assert "12 MiB" in caught.value.message


@pytest.mark.parametrize("body", [b"{", b"\xff"])
async def test_invalid_json_is_unusable(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    install_client(monkeypatch, FakeResponse(chunks=[body]))

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert (caught.value.status_code, caught.value.code) == (422, "skill_source_snapshot_unusable")


@pytest.mark.parametrize("value", [None, [], "text", 42])
async def test_response_must_be_json_object(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    install_client(monkeypatch, FakeResponse(chunks=[encoded_payload(value)]))

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert caught.value.code == "skill_source_snapshot_unusable"


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "other/repo"},
        {"source": 42},
        {"slug": "other"},
        {"slug": None},
        {"id": "owner/repo/other"},
        {"id": "other/repo/skill"},
        {"id": "owner-repo-skill"},
        {"id": 42},
        {"hash": 42},
    ],
)
async def test_response_identity_and_hash_are_validated(monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    value = payload()
    value.update(changes)
    install_client(monkeypatch, FakeResponse(chunks=[encoded_payload(value)]))

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert (caught.value.status_code, caught.value.code) == (422, "skill_source_snapshot_unusable")


@pytest.mark.parametrize("files", [None, {}, [], ["file"], [{"path": 1, "contents": "text"}], [{"path": "SKILL.md", "contents": 1}], [{"path": "SKILL.md"}]])
async def test_file_path_and_contents_must_be_strings(monkeypatch: pytest.MonkeyPatch, files: Any) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    value = payload()
    value["files"] = files
    install_client(monkeypatch, FakeResponse(chunks=[encoded_payload(value)]))

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert (caught.value.status_code, caught.value.code) == (422, "skill_source_snapshot_unusable")


@pytest.mark.parametrize("entry", [{"path": "\ud800", "contents": "text"}, {"path": "SKILL.md", "contents": "\ud800"}])
async def test_unencodable_utf8_surrogates_are_rejected(monkeypatch: pytest.MonkeyPatch, entry: dict[str, str]) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    value = payload()
    value["files"] = [entry]
    body = json.dumps(value).encode("utf-8")
    install_client(monkeypatch, FakeResponse(chunks=[body]))

    with pytest.raises(SkillSourceProviderError) as caught:
        await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert caught.value.code == "skill_source_snapshot_unusable"


async def test_successful_snapshot_preserves_bytes_hash_reference_and_raw_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "token")
    value = payload()
    value["files"] = [{"path": "../SKILL.md", "contents": "hello"}, {"path": "docs/雪.txt", "contents": "雪"}]
    install_client(monkeypatch, FakeResponse(chunks=[encoded_payload(value)[:17], encoded_payload(value)[17:]]))

    snapshot = await SkillsShProvider().fetch_snapshot(REFERENCE)

    assert snapshot.reference is REFERENCE
    assert snapshot.source_url == "https://skills.sh/owner/repo/skill"
    assert snapshot.upstream_hash == "upstream-sha"
    assert [(file.path, file.content) for file in snapshot.files] == [("../SKILL.md", b"hello"), ("docs/雪.txt", "雪".encode())]
    assert isinstance(snapshot.files, tuple)
