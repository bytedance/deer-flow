"""CLI contract for scripts/setup_wizard.py, exercised in a disposable checkout."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import httpx
import pytest
import yaml
from dotenv import dotenv_values
from wizard.providers import LLM_PROVIDERS

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def wizard_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "checkout"
    scripts_dir = checkout / "scripts"
    scripts_dir.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "setup_wizard.py", scripts_dir / "setup_wizard.py")
    return checkout


def _run_wizard(checkout: Path, *args: str, answers: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("DEER_FLOW_") and name not in {"PYTHONPATH", "PYTHONHOME"}}
    command = [sys.executable]
    if answers is not None:
        # Select the numbered terminal UI and keep hidden key entry off the real tty.
        command += [
            "-c",
            dedent("""
                import getpass
                import runpy
                import sys

                sys.stdin.isatty = sys.stdout.isatty = lambda: True
                getpass.getpass = lambda prompt: "wizard-gemini-key"
                runpy.run_path(sys.argv.pop(1), run_name="__main__")
            """),
        ]
    return subprocess.run(
        [*command, str(checkout / "scripts" / "setup_wizard.py"), *args],
        cwd=checkout,
        env=env,
        stdin=subprocess.DEVNULL if answers is None else None,
        input=answers,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )


def test_help_prints_usage_without_starting_the_wizard(wizard_checkout: Path):
    result = _run_wizard(wizard_checkout, "--help")

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout
    assert "Welcome to DeerFlow Setup!" not in result.stdout
    assert "Non-interactive environment detected" not in result.stdout


def test_unknown_flag_exits_2_with_usage_error(wizard_checkout: Path):
    result = _run_wizard(wizard_checkout, "--verbos")

    assert result.returncode == 2
    assert "unrecognized arguments: --verbos" in result.stderr
    assert "Welcome to DeerFlow Setup!" not in result.stdout


def test_no_arguments_still_enters_the_wizard(wizard_checkout: Path):
    result = _run_wizard(wizard_checkout)

    # The subprocess has no tty, so the wizard reports that instead of prompting.
    assert result.returncode == 1, result.stderr
    assert "Non-interactive environment detected" in result.stdout


def _native_gemini_client(wizard_checkout, monkeypatch, model_input=""):
    from langchain_google_genai import ChatGoogleGenerativeAI

    from deerflow.config.app_config import AppConfig
    from deerflow.models.factory import create_chat_model

    shutil.copytree(REPO_ROOT / "scripts" / "wizard", wizard_checkout / "scripts" / "wizard")
    shutil.copyfile(REPO_ROOT / "config.example.yaml", wizard_checkout / "config.example.yaml")
    provider_number = next(i for i, provider in enumerate(LLM_PROVIDERS, 1) if provider.name == "google")
    # Accept the remaining defaults, even if the old model menu needs a retry.
    answers = f"{provider_number}\n{model_input}\n" + "\n" * 6
    result = _run_wizard(wizard_checkout, answers=answers)
    assert result.returncode == 0, result.stderr

    config_path = wizard_checkout / "config.yaml"
    model = yaml.safe_load(config_path.read_text(encoding="utf-8"))["models"][0]
    assert model["use"] == "langchain_google_genai:ChatGoogleGenerativeAI"
    assert model["api_key"] == "$GEMINI_API_KEY"
    assert "gemini_api_key" not in model
    assert "base_url" not in model
    assert "gemini-2.0-flash" not in result.stdout

    key = dotenv_values(wizard_checkout / ".env")["GEMINI_API_KEY"]
    assert key == "wizard-gemini-key"
    extensions_path = wizard_checkout / "extensions_config.json"
    extensions_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions_path))
    monkeypatch.setenv("GEMINI_API_KEY", key)
    monkeypatch.setenv("GOOGLE_API_KEY", "other-google-key")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "false")
    config = AppConfig.from_file(str(config_path))
    client = create_chat_model(app_config=config, attach_tracing=False)
    assert isinstance(client, ChatGoogleGenerativeAI)
    assert client.model.removeprefix("models/") == model["model"]
    assert client.google_api_key.get_secret_value() == key
    return client


def _capture_gemini_requests(monkeypatch, *response_parts):
    requests = []
    replies = iter(response_parts)

    def respond(request):
        requests.append(json.loads(request.content))
        content = {"role": "model", "parts": next(replies)}
        body = {"candidates": [{"content": content, "finishReason": "STOP"}]}
        if request.url.path.endswith(":streamGenerateContent"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(body)}\n\n")
        return httpx.Response(200, json=body)

    transport = httpx.MockTransport(respond)
    # Exercise the SDK's HTTPX transport even when its optional aiohttp backend is installed.
    monkeypatch.setattr("google.genai._api_client.has_aiohttp", False)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: transport.handle_request(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", lambda self, request: transport.handle_async_request(request))
    return requests


def test_native_gemini_setup_accepts_custom_model(wizard_checkout, monkeypatch):
    client = _native_gemini_client(wizard_checkout, monkeypatch, "  gemini-2.5-flash  ")
    assert client.model.removeprefix("models/") == "gemini-2.5-flash"
    requests = _capture_gemini_requests(monkeypatch, [{"text": "Hello"}])
    client.invoke("Hello", temperature=0.3)

    [payload] = requests
    assert payload["generationConfig"]["temperature"] == 0.3


def test_native_gemini_default_omits_unsupported_parameters(wizard_checkout, monkeypatch):
    client = _native_gemini_client(wizard_checkout, monkeypatch)
    assert client.model.removeprefix("models/") == "gemini-3.8-flash"
    requests = _capture_gemini_requests(monkeypatch, [{"text": "Hello"}])
    client.invoke("Hello")

    [payload] = requests
    assert {"candidateCount", "temperature"}.isdisjoint(payload.get("generationConfig", {}))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["invoke", "astream"])
async def test_native_gemini_default_round_trips_tool_call_ids(wizard_checkout, monkeypatch, stream):
    from langchain_core.messages import HumanMessage, message_chunk_to_message
    from langchain_core.tools import tool

    @tool
    def lookup(key: str) -> str:
        """Look up a key."""
        return key.upper()

    call_parts = [
        {"functionCall": {"name": "lookup", "args": {"key": "abc"}, "id": "call-a"}, "thoughtSignature": "c2ln"},
        {"functionCall": {"name": "lookup", "args": {"key": "xyz"}, "id": "call-b"}},
    ]
    requests = _capture_gemini_requests(monkeypatch, call_parts, [{"text": "Done"}])
    client = _native_gemini_client(wizard_checkout, monkeypatch).bind_tools([lookup])
    prompt = HumanMessage("Look up abc and xyz")
    if stream:
        first, *rest = [chunk async for chunk in client.astream([prompt])]
        reply = message_chunk_to_message(first + rest)
    else:
        reply = client.invoke([prompt])
    results = [lookup.invoke(tool_call) for tool_call in reversed(reply.tool_calls)]
    client.invoke([prompt, reply, *results])

    _, continuation = requests
    assert [call["id"] for call in reply.tool_calls] == ["call-a", "call-b"]
    assert continuation["contents"][-2]["parts"] == call_parts
    responses = [part["functionResponse"] for part in continuation["contents"][-1]["parts"]]
    assert responses == [
        {"id": "call-b", "name": "lookup", "response": {"output": "XYZ"}},
        {"id": "call-a", "name": "lookup", "response": {"output": "ABC"}},
    ]


def test_inference_net_provider_registered_in_wizard():
    provider = next((p for p in LLM_PROVIDERS if p.name == "inference_net"), None)
    assert provider is not None
    assert provider.display_name == "Inference.net"
    assert provider.use == "langchain_openai:ChatOpenAI"
    assert provider.env_var == "INFERENCE_API_KEY"
    assert provider.default_model == "moonshotai/kimi-k3.1-pro"
    assert provider.extra_config["base_url"] == "https://api.inference.net/v1"
    assert provider.model_vision_overrides["moonshotai/kimi-k3.1-pro"] is True
    assert provider.extra_config["supports_vision"] is False
