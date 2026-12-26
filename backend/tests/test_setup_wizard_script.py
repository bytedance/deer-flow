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
                getpass.getpass = lambda prompt: "wizard-test-key"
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


def _run_provider_setup(wizard_checkout, provider_name, model_input):
    shutil.copytree(REPO_ROOT / "scripts" / "wizard", wizard_checkout / "scripts" / "wizard")
    shutil.copyfile(REPO_ROOT / "config.example.yaml", wizard_checkout / "config.example.yaml")
    provider_number = next(i for i, provider in enumerate(LLM_PROVIDERS, 1) if provider.name == provider_name)
    # Accept the remaining defaults, even if the old model menu needs a retry.
    answers = f"{provider_number}\n{model_input}\n" + "\n" * 6
    result = _run_wizard(wizard_checkout, answers=answers)
    assert result.returncode == 0, result.stderr
    return result


@pytest.mark.parametrize("model_input,expected", [("", "spark-x2.6"), ("2", "spark-x2.6-4b")])
def test_sparkmaas_writes_chat_config(wizard_checkout, model_input, expected):
    _run_provider_setup(wizard_checkout, "sparkmaas", model_input)
    model = yaml.safe_load((wizard_checkout / "config.yaml").read_text(encoding="utf-8"))["models"][0]
    assert model["model"] == expected
    assert model["use"] == "langchain_openai:ChatOpenAI"
    assert model["base_url"] == "https://maas-api.cn-huabei-1.xf-yun.com/v2"
    assert model["api_key"] == "$SPARKMAAS_API_KEY"
    assert dotenv_values(wizard_checkout / ".env")["SPARKMAAS_API_KEY"] == "wizard-test-key"
    assert model["supports_thinking"] is True
    assert model["when_thinking_enabled"]["extra_body"]["thinking"]["type"] == "enabled"
    assert model["when_thinking_disabled"]["extra_body"]["thinking"]["type"] == "disabled"


def _native_gemini_client(wizard_checkout, monkeypatch, model_input=""):
    from langchain_google_genai import ChatGoogleGenerativeAI

    from deerflow.config.app_config import AppConfig
    from deerflow.models.factory import create_chat_model

    result = _run_provider_setup(wizard_checkout, "google", model_input)

    config_path = wizard_checkout / "config.yaml"
    model = yaml.safe_load(config_path.read_text(encoding="utf-8"))["models"][0]
    assert model["use"] == "langchain_google_genai:ChatGoogleGenerativeAI"
    assert model["api_key"] == "$GEMINI_API_KEY"
    assert "gemini_api_key" not in model
    assert "base_url" not in model
    assert "gemini-2.0-flash" not in result.stdout

    key = dotenv_values(wizard_checkout / ".env")["GEMINI_API_KEY"]
    assert key == "wizard-test-key"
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


@pytest.mark.parametrize(
    "mode",
    ["bound-raw", "bound-dict", "request-raw", "request-dict"],
)
@pytest.mark.parametrize("model_input", ["", "  gemini-2.5-flash  "], ids=["default-model", "custom-model"])
def test_native_gemini_serializes_str_replace_argument_contract(wizard_checkout, monkeypatch, model_input, mode):
    from jsonschema import Draft202012Validator
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from deerflow.sandbox.tools import read_file_tool, str_replace_tool

    client = _native_gemini_client(wizard_checkout, monkeypatch, model_input)
    requests = _capture_gemini_requests(monkeypatch, [{"text": "Done"}])
    replacement = convert_to_openai_tool(str_replace_tool) if mode.endswith("dict") else str_replace_tool
    if mode.startswith("bound"):
        client.bind_tools([read_file_tool, replacement], tool_choice="str_replace").invoke("Edit the file")
    else:
        client.invoke("Edit the file", tools=[convert_to_openai_tool(read_file_tool), replacement], tool_choice="str_replace")

    [payload] = requests
    declarations = {decl["name"]: decl for tool in payload["tools"] for decl in tool["functionDeclarations"]}
    replacement = declarations["str_replace"]
    # The locked Gemini Developer SDK serializes this nested field using its proto name.
    schema = replacement.get("parametersJsonSchema", replacement.get("parameters_json_schema"))
    assert schema == str_replace_tool.tool_call_schema.model_json_schema()
    assert "parameters" not in replacement
    assert declarations["read_file"]["parameters"]["required"] == ["path"]
    assert payload["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"] == ["str_replace"]

    validator = Draft202012Validator(schema)
    path = "/mnt/user-data/workspace/note.txt"
    edit = {"old_str": "before", "new_str": ""}
    assert validator.is_valid({"path": path, **edit, "replace_all": True})
    assert validator.is_valid({"path": path, "edits": [edit]})
    assert not validator.is_valid({"path": path})
    assert not validator.is_valid({"path": path, "edits": [edit], **edit})
    assert not validator.is_valid({"path": path, **edit, "replace_all": None})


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


@pytest.mark.parametrize("model_input", ["", "  gemini-2.5-flash  "], ids=["gemini-3.8-flash", "gemini-2.5-flash"])
def test_native_gemini_pairs_tool_results_by_occurrence_when_call_ids_repeat(wizard_checkout, monkeypatch, model_input):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langchain_core.tools import tool

    @tool
    def lookup(key: str) -> str:
        """Look up a key."""
        return f"VAL:{key}"

    turn1_parts = [
        {"functionCall": {"name": "lookup", "args": {"key": "first-a"}, "id": "call-0"}, "thoughtSignature": "c2lnMQ=="},
        {"functionCall": {"name": "lookup", "args": {"key": "first-b"}, "id": "call-1"}},
    ]
    turn2_parts = [
        {"functionCall": {"name": "lookup", "args": {"key": "second-a"}, "id": "call-0"}, "thoughtSignature": "c2lnMg=="},
        {"functionCall": {"name": "lookup", "args": {"key": "second-b"}, "id": "call-1"}},
    ]
    requests = _capture_gemini_requests(
        monkeypatch,
        turn1_parts,
        turn2_parts,
        [{"text": "All done"}],
        [{"text": "Recovered"}],
        [{"text": "Delayed pair"}],
        [{"text": "Latest matching"}],
    )
    client = _native_gemini_client(wizard_checkout, monkeypatch, model_input).bind_tools([lookup])

    prompt = HumanMessage("Compare two batches")
    reply1 = client.invoke([prompt])
    results1 = [lookup.invoke(tc) for tc in reply1.tool_calls]
    reply2 = client.invoke([prompt, reply1, *results1])
    # Reverse arrival order on the second turn even though it reuses call-0 and call-1.
    results2 = [lookup.invoke(tc) for tc in reversed(reply2.tool_calls)]
    transcript = [prompt, reply1, *results1, reply2, *results2, HumanMessage("Summarize")]
    client.invoke(transcript)

    # Caller-owned messages and metadata must not be mutated in place.
    assert [tc["id"] for tc in reply1.tool_calls] == ["call-0", "call-1"]
    assert [tc["id"] for tc in reply2.tool_calls] == ["call-0", "call-1"]
    assert [m.tool_call_id for m in results1] == ["call-0", "call-1"]
    assert [m.tool_call_id for m in results2] == ["call-1", "call-0"]
    assert set(reply1.additional_kwargs["__gemini_function_call_thought_signatures__"]) == {"call-0"}
    assert set(reply2.additional_kwargs["__gemini_function_call_thought_signatures__"]) == {"call-0"}

    final_payload = requests[2]
    contents = final_payload["contents"]
    turn1_resp = [p["functionResponse"] for p in contents[2]["parts"]]
    turn2_resp = [p["functionResponse"] for p in contents[4]["parts"]]
    assert [r["response"] for r in turn1_resp] == [{"output": "VAL:first-a"}, {"output": "VAL:first-b"}]
    assert [r["response"] for r in turn2_resp] == [{"output": "VAL:second-b"}, {"output": "VAL:second-a"}]
    assert contents[1]["parts"][0]["thoughtSignature"] == "c2lnMQ=="
    assert contents[3]["parts"][0]["thoughtSignature"] == "c2lnMg=="
    if not model_input:
        assert contents[1]["parts"] == turn1_parts
        assert contents[3]["parts"] == turn2_parts
        assert [(r["id"], r["name"]) for r in turn1_resp] == [("call-0", "lookup"), ("call-1", "lookup")]
        assert [(r["id"], r["name"]) for r in turn2_resp] == [("call-1", "lookup"), ("call-0", "lookup")]

    # An earlier interrupted call whose ID is reused in a later turn must not steal the later turn's result
    # (nor receive a duplicate result emitted for that latest turn).
    interrupted_ai = AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"key": "aborted"}, "id": "call-0", "type": "tool_call"}])
    retried_ai = AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"key": "fresh"}, "id": "call-0", "type": "tool_call"}])
    retried_tool = ToolMessage(content="VAL:fresh", tool_call_id="call-0", name="lookup")
    duplicate_tool = ToolMessage(content="VAL:dup", tool_call_id="call-0", name="lookup")
    client.invoke([HumanMessage("Start"), interrupted_ai, HumanMessage("Retry"), retried_ai, retried_tool, duplicate_tool])

    retry_contents = requests[3]["contents"]
    assert all("functionResponse" not in part for part in retry_contents[2]["parts"])
    assert [(p["functionResponse"]["name"], p["functionResponse"]["response"]) for p in retry_contents[4]["parts"]] == [
        ("lookup", {"output": "VAL:fresh"}),
    ]

    # When differently named tools reuse an ID and results arrive out of order, both open slots
    # must be preserved and paired by tool name without cross-labeling payloads.
    bash_ai = AIMessage(content="", tool_calls=[{"name": "bash", "args": {"command": "pwd"}, "id": "call-0", "type": "tool_call"}])
    ls_ai = AIMessage(content="", tool_calls=[{"name": "ls", "args": {"path": "."}, "id": "call-0", "type": "tool_call"}])
    bash_result = ToolMessage(content="bash output", tool_call_id="call-0", name="bash")
    ls_result = ToolMessage(content="listing", tool_call_id="call-0", name="ls")
    client.invoke([bash_ai, HumanMessage("next"), ls_ai, bash_result, ls_result])

    delayed_contents = requests[4]["contents"]
    delayed_bash_resp = [p["functionResponse"] for p in delayed_contents[1]["parts"]]
    delayed_ls_resp = [p["functionResponse"] for p in delayed_contents[4]["parts"]]
    assert [(r["name"], r["response"]) for r in delayed_bash_resp] == [("bash", {"output": "bash output"})]
    assert [(r["name"], r["response"]) for r in delayed_ls_resp] == [("ls", {"output": "listing"})]
    if not model_input:
        assert [r["id"] for r in delayed_bash_resp] == ["call-0"]
        assert [r["id"] for r in delayed_ls_resp] == ["call-0"]

    # When the same tool was retried before a differently named tool reused the ID, a delayed
    # named result must attach to the latest matching (ID, name) turn while leaving the earlier
    # interrupted same-tool turn unanswered.
    early_bash_ai = AIMessage(content="", tool_calls=[{"name": "bash", "args": {"command": "aborted"}, "id": "call-0", "type": "tool_call"}])
    latest_bash_ai = AIMessage(content="", tool_calls=[{"name": "bash", "args": {"command": "retried"}, "id": "call-0", "type": "tool_call"}])
    client.invoke([early_bash_ai, HumanMessage("retry"), latest_bash_ai, HumanMessage("list too"), ls_ai, bash_result, ls_result])

    three_turn_contents = requests[5]["contents"]
    assert all("functionResponse" not in part for part in three_turn_contents[1]["parts"])
    assert [(p["functionResponse"]["name"], p["functionResponse"]["response"]) for p in three_turn_contents[3]["parts"]] == [
        ("bash", {"output": "bash output"}),
    ]
    assert [(p["functionResponse"]["name"], p["functionResponse"]["response"]) for p in three_turn_contents[6]["parts"]] == [
        ("ls", {"output": "listing"}),
    ]
