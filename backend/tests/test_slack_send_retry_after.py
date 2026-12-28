"""Slack replies wait for a 429 Retry-After instead of the 1s/2s backoff."""

from __future__ import annotations

import asyncio
import json
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.response import addinfourl

import pytest
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from app.channels.message_bus import MessageBus, OutboundMessage, ResolvedAttachment
from app.channels.slack import SLACK_MAX_OUTBOUND_RETRY_DELAY_SECONDS, SlackChannel


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _api_error(status_code: int, headers: dict | None):
    response = SimpleNamespace(status_code=status_code, headers={} if headers is None else headers)
    return SlackApiError("ratelimited", response)


def _channel():
    channel = SlackChannel(bus=MessageBus(), config={"bot_token": "xoxb-test", "app_token": "xapp-test"})
    client = SimpleNamespace(posts=[])

    def chat_postMessage(**kwargs):
        client.posts.append(kwargs)
        return {"ok": True, "ts": "1.0"}

    client.chat_postMessage = chat_postMessage
    channel._web_client = client
    return channel, client


def _patch_retry_sleep(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("app.channels.base.asyncio.sleep", fake_sleep)
    return sleeps


def _reply(text: str = "hello") -> OutboundMessage:
    return OutboundMessage(channel_name="slack", chat_id="C123", thread_id="t1", text=text)


def _install(client, failures: list[BaseException]):
    real = client.chat_postMessage
    pending = list(failures)

    def flaky(**kwargs):
        if pending:
            raise pending.pop(0)
        return real(**kwargs)

    client.chat_postMessage = flaky


class TestSlackSendRetryAfter:
    def test_rate_limited_reply_waits_for_retry_after(self, monkeypatch):
        async def go():
            channel, client = _channel()
            sleeps = _patch_retry_sleep(monkeypatch)
            _install(client, [_api_error(429, {"Retry-After": "12"})])

            await channel.send(_reply())

            assert sleeps == [12.0]
            assert [post["text"] for post in client.posts] == ["hello"]

        _run(go())

    def test_lowercase_header_and_second_hint(self, monkeypatch):
        async def go():
            channel, client = _channel()
            sleeps = _patch_retry_sleep(monkeypatch)
            _install(
                client,
                [
                    _api_error(429, {"retry-after": "5"}),
                    _api_error(429, {"Retry-After": "8"}),
                ],
            )

            await channel.send(_reply("again"))

            assert sleeps == [5.0, 8.0]
            assert len(client.posts) == 1

        _run(go())

    def test_hint_above_the_budget_abandons_without_sleeping(self, monkeypatch):
        async def go():
            channel, client = _channel()
            sleeps = _patch_retry_sleep(monkeypatch)
            _install(client, [_api_error(429, {"Retry-After": "120"})])

            with pytest.raises(SlackApiError):
                await channel.send(_reply())

            assert sleeps == []
            assert client.posts == []
            assert SLACK_MAX_OUTBOUND_RETRY_DELAY_SECONDS == 15.0

        _run(go())

    def test_hint_at_the_budget_is_still_waited_out(self, monkeypatch):
        async def go():
            channel, client = _channel()
            sleeps = _patch_retry_sleep(monkeypatch)
            _install(client, [_api_error(429, {"Retry-After": "15"})])

            await channel.send(_reply())

            assert sleeps == [15.0]

        _run(go())

    def test_short_hint_does_not_shrink_the_backoff(self, monkeypatch):
        async def go():
            channel, client = _channel()
            sleeps = _patch_retry_sleep(monkeypatch)
            _install(client, [_api_error(429, {"Retry-After": "0.25"})])

            await channel.send(_reply())

            assert sleeps == [1.0]

        _run(go())

    @pytest.mark.parametrize(
        "error",
        [
            ConnectionError("reset"),
            _api_error(429, {}),
            _api_error(429, {"Retry-After": "soon"}),
            _api_error(429, {"Retry-After": "nan"}),
            _api_error(500, {"Retry-After": "40"}),
        ],
    )
    def test_unusable_hint_keeps_exponential_backoff(self, monkeypatch, error):
        async def go():
            channel, client = _channel()
            sleeps = _patch_retry_sleep(monkeypatch)
            _install(client, [error, error])

            await channel.send(_reply())

            assert sleeps == [1, 2]

        _run(go())

    def test_three_attempts_still_drop_the_reply(self, monkeypatch):
        async def go():
            channel, client = _channel()
            sleeps = _patch_retry_sleep(monkeypatch)
            _install(client, [_api_error(429, {"Retry-After": "15"})] * 3)

            with pytest.raises(SlackApiError):
                await channel.send(_reply())

            assert sleeps == [15.0, 15.0]
            assert client.posts == []

        _run(go())


@pytest.mark.parametrize(
    ("stage", "status", "hint", "failures", "expected_sleeps", "delivered"),
    [
        pytest.param("files.getUploadURLExternal", 429, "12", 1, [12], True, id="request-url"),
        pytest.param("upload", 429, "15", 1, [15], True, id="transfer-at-budget"),
        pytest.param("files.completeUploadExternal", 429, "3", 1, [3], True, id="share"),
        pytest.param("files.completeUploadExternal", 429, "16", 1, [], False, id="over-budget"),
        pytest.param("upload", 429, None, 2, [1, 2], True, id="missing-hint"),
        pytest.param("files.getUploadURLExternal", 429, "soon", 3, [1, 2], False, id="exhausted"),
        pytest.param("files.completeUploadExternal", 500, "3", 1, [], False, id="server-error"),
        pytest.param("files.completeUploadExternal", None, None, 1, [], False, id="response-lost"),
    ],
)
def test_file_upload_retry(monkeypatch, tmp_path, stage, status, hint, failures, expected_sleeps, delivered):
    channel = SlackChannel(bus=MessageBus(), config={})
    channel._web_client = WebClient(token="xoxb-test")
    sleeps = _patch_retry_sleep(monkeypatch)
    path = tmp_path / "report.txt"
    content = b"attachment contents"
    path.write_bytes(content)
    attachment = ResolvedAttachment("/outputs/report.txt", path, path.name, "text/plain", len(content), False)
    msg = _reply()
    msg.thread_ts = "123.45"

    # Both Web API calls and the binary upload use urllib. Inject failures below
    # the SDK so each step surfaces the same exception type it would in production.
    requests = []
    errors_sent = []
    upload_url = "https://files.slack.test/upload"

    def open_request(opener, request, *args, **kwargs):
        step = request.full_url.rsplit("/", 1)[-1]
        requests.append((step, request.data))
        headers = Message()
        if step == stage and len(errors_sent) < failures:
            errors_sent.append(step)
            if status is None:
                raise TimeoutError("response lost")
            if status == 429:
                # The sandbox can regenerate this path before the next attempt.
                path.write_bytes(b"a newer revision of the report")
            if hint is not None:
                headers["Retry-After"] = hint
            raise HTTPError(request.full_url, status, "test failure", headers, BytesIO(b'{"ok":false}'))
        responses = {
            "files.getUploadURLExternal": json.dumps({"ok": True, "file_id": "F1", "upload_url": upload_url}).encode(),
            "upload": b"ok",
            "files.completeUploadExternal": b'{"ok":true,"files":[{"id":"F1"}]}',
        }
        return addinfourl(BytesIO(responses[step]), headers, request.full_url, code=200)

    monkeypatch.setattr("urllib.request.OpenerDirector.open", open_request)
    assert _run(channel.send_file(msg, attachment)) is delivered
    assert len(errors_sent) == failures
    assert sleeps == expected_sleeps
    assert sum(step == stage for step, _ in requests) == failures + int(delivered)
    expected_completions = (failures if stage == "files.completeUploadExternal" else 0) + int(delivered)
    assert sum(step == "files.completeUploadExternal" for step, _ in requests) == expected_completions
    for step, body in requests:
        if step == "upload":
            assert body == content
        elif step == "files.getUploadURLExternal":
            assert parse_qs(body.decode()) == {"filename": [path.name], "length": [str(len(content))]}
        elif step == "files.completeUploadExternal":
            form = parse_qs(body.decode())
            assert form["channel_id"] == [msg.chat_id]
            assert form["thread_ts"] == [msg.thread_ts]
            assert json.loads(form["files"][0]) == [{"id": "F1", "title": path.name}]
