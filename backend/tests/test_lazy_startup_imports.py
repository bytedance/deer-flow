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
    for name in ("langchain_openai", "langchain_openai.chat_models.base", "langchain_anthropic"):
        monkeypatch.setitem(sys.modules, name, None)  # any real import would raise ImportError

    assert provider_types.is_chat_anthropic(object()) is False
    assert provider_types.is_base_chat_openai(object()) is False
    assert provider_types.is_base_chat_openai_class(object) is False
    assert provider_types.is_chat_openai_class(object) is False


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
