"""Startup-import regression tests.

Vendor provider SDKs (``openai``/``langchain_openai`` and
``anthropic``/``langchain_anthropic``) add roughly a thousand modules and
tens of MiB to process start. They are only needed once a model configuration
selects that provider, so importing the Gateway or the embedded client must not
load them, while the provider-class checks keep their exact behaviour once the
provider is loaded.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types

import pytest

from deerflow.models import provider_types

_PROVIDER_SDK_MODULES = (
    "langchain_openai",
    "openai",
    "tiktoken",
    "langchain_anthropic",
    "anthropic",
)


def _loaded_after_import(module_name: str, cwd, *, extra: str = "") -> dict[str, bool]:
    """Import *module_name* in a fresh interpreter and report which SDKs got loaded."""
    script = f"""
import importlib, json, sys
importlib.import_module({module_name!r})
{extra}
print(json.dumps({{name: name in sys.modules for name in {list(_PROVIDER_SDK_MODULES)!r}}}))
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("module_name", ["app.gateway.app", "deerflow.client"])
def test_entrypoints_do_not_import_provider_sdks(module_name, tmp_path):
    loaded = _loaded_after_import(module_name, tmp_path)

    assert loaded == {name: False for name in _PROVIDER_SDK_MODULES}


def test_model_content_compatibility_checks_do_not_import_provider_sdks(tmp_path):
    loaded = _loaded_after_import(
        "deerflow.agents.middlewares.model_content_compatibility_middleware",
        tmp_path,
        extra=("from deerflow.agents.middlewares import model_content_compatibility_middleware as m\nassert m._accepts_plaintext_document(object()) is False\nassert m._accepts_http_file_urls(object()) is False\n"),
    )

    assert loaded == {name: False for name in _PROVIDER_SDK_MODULES}


def test_provider_types_match_isinstance_once_provider_is_loaded(monkeypatch):
    class FakeBase:
        pass

    class FakeChild(FakeBase):
        pass

    module = types.ModuleType("fake_provider_pkg")
    module.FakeBase = FakeBase
    monkeypatch.setitem(sys.modules, "fake_provider_pkg", module)

    assert provider_types.is_loaded_instance(FakeChild(), "fake_provider_pkg:FakeBase")
    assert not provider_types.is_loaded_instance(object(), "fake_provider_pkg:FakeBase")
    assert not provider_types.is_loaded_instance(FakeChild(), "fake_provider_missing:FakeBase")
    assert not provider_types.is_loaded_instance(FakeChild(), "fake_provider_pkg:Missing")


def test_provider_types_report_false_without_importing_when_provider_is_absent(monkeypatch):
    for name in ("langchain_openai", "langchain_openai.chat_models.base", "langchain_anthropic", "langchain_anthropic.chat_models"):
        monkeypatch.setitem(sys.modules, name, None)  # any real import would raise ImportError

    assert provider_types.is_chat_anthropic(object()) is False
    assert provider_types.is_base_chat_openai(object()) is False
    assert provider_types.is_base_chat_openai_class(object) is False
    assert provider_types.is_chat_openai_class(object) is False


def test_provider_types_recognise_defining_modules_before_package_reexport(monkeypatch):
    class FakeChatOpenAI:
        pass

    class FakeChatAnthropic:
        pass

    openai_pkg = types.ModuleType("langchain_openai")
    openai_base = types.ModuleType("langchain_openai.chat_models.base")
    openai_base.ChatOpenAI = FakeChatOpenAI
    monkeypatch.setitem(sys.modules, "langchain_openai", openai_pkg)
    monkeypatch.setitem(sys.modules, "langchain_openai.chat_models.base", openai_base)

    anthropic_pkg = types.ModuleType("langchain_anthropic")
    anthropic_chat_models = types.ModuleType("langchain_anthropic.chat_models")
    anthropic_chat_models.ChatAnthropic = FakeChatAnthropic
    monkeypatch.setitem(sys.modules, "langchain_anthropic", anthropic_pkg)
    monkeypatch.setitem(sys.modules, "langchain_anthropic.chat_models", anthropic_chat_models)

    assert not hasattr(openai_pkg, "ChatOpenAI")
    assert provider_types.is_chat_openai_class(FakeChatOpenAI) is True
    assert provider_types.is_chat_openai_class(object) is False

    assert not hasattr(anthropic_pkg, "ChatAnthropic")
    assert provider_types.is_chat_anthropic(FakeChatAnthropic()) is True
    assert provider_types.is_chat_anthropic(object()) is False


def test_provider_types_fall_back_to_stubbed_top_level_package(monkeypatch):
    class StubChatOpenAI:
        pass

    class StubChatAnthropic:
        pass

    openai_pkg = types.ModuleType("langchain_openai")
    openai_pkg.ChatOpenAI = StubChatOpenAI
    anthropic_pkg = types.ModuleType("langchain_anthropic")
    anthropic_pkg.ChatAnthropic = StubChatAnthropic

    monkeypatch.setitem(sys.modules, "langchain_openai.chat_models.base", None)
    monkeypatch.setitem(sys.modules, "langchain_openai", openai_pkg)
    monkeypatch.setitem(sys.modules, "langchain_anthropic.chat_models", None)
    monkeypatch.setitem(sys.modules, "langchain_anthropic", anthropic_pkg)

    assert provider_types.is_chat_openai_class(StubChatOpenAI) is True
    assert provider_types.is_chat_anthropic(StubChatAnthropic()) is True


def test_concurrent_first_use_wraps_chat_openai_during_mid_import(tmp_path):
    script = """
import importlib.abc
import importlib.machinery
import json
import sys
import threading
import traceback

import httpx
from langchain_core.utils.function_calling import convert_to_openai_tool

from deerflow.config.app_config import AppConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.models import factory, provider_types
from deerflow.models.response_errors import EmptyModelResponseError
from deerflow.sandbox.tools import str_replace_tool

assert "langchain_openai" not in sys.modules
assert "langchain_openai.chat_models.base" not in sys.modules

base_ready = threading.Event()
resume_first = threading.Event()
mid_import_state = {}
thread_errors = []


class _PauseAfterChatModels(importlib.abc.MetaPathFinder):
    def __init__(self):
        self._installed = False

    def find_spec(self, fullname, path, target=None):
        if fullname != "langchain_openai.chat_models" or self._installed:
            return None
        self._installed = True
        sys.meta_path.remove(self)
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        assert spec is not None and spec.loader is not None
        real_exec = spec.loader.exec_module

        def wrapped_exec(module):
            real_exec(module)
            assert "langchain_openai.chat_models.base" in sys.modules
            assert not hasattr(sys.modules["langchain_openai"], "ChatOpenAI")
            base_ready.set()
            assert resume_first.wait(timeout=30), "timed out waiting for second thread check"

        spec.loader.exec_module = wrapped_exec
        return spec


sys.meta_path.insert(0, _PauseAfterChatModels())

orig_is_chat_openai_class = provider_types.is_chat_openai_class
second_thread_id = None


def spy_is_chat_openai_class(model_class):
    result = orig_is_chat_openai_class(model_class)
    if threading.get_ident() == second_thread_id:
        mid_import_state["package_has_attr"] = hasattr(sys.modules.get("langchain_openai"), "ChatOpenAI")
        mid_import_state["base_has_attr"] = hasattr(sys.modules.get("langchain_openai.chat_models.base"), "ChatOpenAI")
        mid_import_state["is_chat_openai_class"] = result
        resume_first.set()
    return result


factory.is_chat_openai_class = spy_is_chat_openai_class

seen_tools = {}
models = {}
errors = {}


def make_client(label):
    def handler(request):
        body = json.loads(request.content)
        tool = body["tools"][0]["function"]
        seen_tools[label] = "oneOf" in tool["parameters"]
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{label}",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [],
            },
        )

    transport = httpx.MockTransport(handler)
    return httpx.Client(transport=transport, trust_env=False)


def build_and_call(label, use, *, wait_for_base=False):
    global second_thread_id
    http_client = make_client(label)
    try:
        if wait_for_base:
            second_thread_id = threading.get_ident()
            assert base_ready.wait(timeout=30), "timed out waiting for base module load"
        model = factory.create_chat_model(
            app_config=AppConfig(
                models=[ModelConfig(name="test-model", model="test-model", use=use)],
                sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
            ),
            attach_tracing=False,
            api_key="sk-test",
            base_url="https://provider.invalid/v1",
            max_retries=0,
            http_client=http_client,
        )
        models[label] = type(model).__name__
        try:
            model.bind_tools([convert_to_openai_tool(str_replace_tool)]).invoke("hi")
            errors[label] = "no-error"
        except Exception as exc:
            errors[label] = type(exc).__name__
            assert isinstance(exc, EmptyModelResponseError), f"{label} raised {type(exc).__name__}: {exc}"
    except Exception:
        thread_errors.append(f"{label}:\\n{traceback.format_exc()}")
    finally:
        http_client.close()
        if not wait_for_base:
            base_ready.set()
            resume_first.set()


t1 = threading.Thread(target=build_and_call, args=("first", "langchain_openai:ChatOpenAI"))
t2 = threading.Thread(target=build_and_call, args=("second", "langchain_openai.chat_models.base:ChatOpenAI"), kwargs={"wait_for_base": True})
t1.start()
t2.start()
t1.join(timeout=60)
t2.join(timeout=60)
assert not t1.is_alive(), "first thread hung"
assert not t2.is_alive(), "second thread hung"
assert not thread_errors, "\\n".join(thread_errors)

print(json.dumps({"mid_import_state": mid_import_state, "models": models, "seen_tools": seen_tools, "errors": errors}))
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout[-2000:]}\nstderr:\n{result.stderr[-2000:]}"
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["mid_import_state"] == {
        "package_has_attr": False,
        "base_has_attr": True,
        "is_chat_openai_class": True,
    }
    assert payload["models"] == {"first": "GuardedChatOpenAI", "second": "GuardedChatOpenAI"}
    assert payload["seen_tools"] == {"first": False, "second": False}
    assert payload["errors"] == {"first": "EmptyModelResponseError", "second": "EmptyModelResponseError"}


def test_provider_types_recognise_real_provider_classes():
    from langchain_anthropic import ChatAnthropic
    from langchain_openai import ChatOpenAI
    from langchain_openai.chat_models.base import BaseChatOpenAI

    anthropic_model = ChatAnthropic(model="claude-sonnet-4-5", api_key="test-key")
    openai_model = ChatOpenAI(model="gpt-4o", api_key="test-key")

    assert provider_types.is_chat_anthropic(anthropic_model)
    assert not provider_types.is_chat_anthropic(openai_model)
    assert provider_types.is_base_chat_openai(openai_model)
    assert not provider_types.is_base_chat_openai(anthropic_model)
    assert provider_types.is_base_chat_openai_class(ChatOpenAI)
    assert provider_types.is_base_chat_openai_class(BaseChatOpenAI)
    assert not provider_types.is_base_chat_openai_class(ChatAnthropic)
    assert provider_types.is_chat_openai_class(ChatOpenAI)
    assert not provider_types.is_chat_openai_class(BaseChatOpenAI)
