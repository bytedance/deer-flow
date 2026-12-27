"""Transcription loads configuration and TLS off-loop and uses async transport on-loop."""

import json
import ssl
import threading
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from app.gateway import deps
from app.gateway.auth.models import User
from app.gateway.authz import AuthContext
from app.gateway.routers.voice_input import transcribe_audio
from deerflow.config.voice_input_config import VoiceInputConfig


@pytest.mark.asyncio
async def test_transcription_does_not_block_on_tls_or_network(monkeypatch):
    loop_thread = threading.get_ident()
    original = ssl.create_default_context
    contexts = []
    requests = []

    def load_config():
        assert threading.get_ident() != loop_thread
        return SimpleNamespace(voice_input=VoiceInputConfig(base_url="https://speech.example/v1", model="stt-test"))

    async def receive():
        return {"type": "http.request", "body": b"audio"}

    def create_context(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        contexts.append(True)
        return original(*args, **kwargs)

    async def send(_transport, request):
        assert threading.get_ident() == loop_thread
        requests.append(await request.aread())
        return httpx.Response(200, content=json.dumps({"text": "spoken task"}).encode())

    monkeypatch.setattr(deps, "get_app_config", load_config)
    monkeypatch.setattr(ssl, "create_default_context", create_context)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    request = Request({"type": "http", "method": "POST", "headers": [(b"content-type", b"audio/webm")]}, receive)
    request.state.auth = AuthContext(user=User(email="tester@example.com"), permissions=["runs:create"])
    result = await transcribe_audio(request)
    assert result.text == "spoken task"
    assert contexts and len(requests) == 1
