from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_FILES = (
    REPOSITORY_ROOT / "docker" / "docker-compose.yaml",
    REPOSITORY_ROOT / "docker" / "docker-compose-dev.yaml",
)
FACTORY_PATH = REPOSITORY_ROOT / "backend" / "packages" / "harness" / "deerflow" / "models" / "factory.py"


class _FakeSecretStr:
    def __init__(self, value: str) -> None:
        self.value = value


def _module(name: str, *, package: bool = False) -> types.ModuleType:
    result = types.ModuleType(name)
    if package:
        result.__path__ = []  # type: ignore[attr-defined]
    return result


class LocalGatewayCredentialContractTests(unittest.TestCase):
    def test_compose_mounts_the_named_credential_only_into_model_callers(self) -> None:
        for compose_path in COMPOSE_FILES:
            with self.subTest(compose=compose_path.name):
                compose = compose_path.read_text(encoding="utf-8")
                self.assertIn("deerflow-local-llm-bridge-token", compose)
                self.assertEqual(compose.count("deerflow-local-llm-bridge-token"), 3)
                self.assertIn("/run/credentials/deerflow-local-llm/bridge-token", compose)
                self.assertNotIn("DEERFLOW_LOCAL_MODEL_BEARER_TOKEN=", compose)
                self.assertNotIn("LOCAL_LLM_GATEWAY_BRIDGE_TOKEN=", compose)

    def test_factory_has_a_dedicated_file_only_injection_path(self) -> None:
        source = FACTORY_PATH.read_text(encoding="utf-8")
        self.assertIn("local_gateway_bearer_token_file", source)
        self.assertIn("load_local_gateway_bearer_token", source)
        self.assertIn("SecretStr", source)
        self.assertIn("llm-gateway.internal", source)

    def test_factory_injects_the_credential_only_for_the_fixed_private_bridge(self) -> None:
        factory, restore = self._load_factory_with_isolated_imports()
        try:
            reads: list[object] = []

            def fake_load(path: object) -> str:
                reads.append(path)
                return "A" * 48

            factory.load_local_gateway_bearer_token = fake_load
            fixed_path = "/run/credentials/deerflow-local-llm/bridge-token"
            settings = {
                "base_url": "http://llm-gateway.internal:4010/v1",
                "local_gateway_bearer_token_file": fixed_path,
            }

            factory._inject_local_gateway_credential(
                settings,
                provider="langchain_openai:ChatOpenAI",
            )

            self.assertEqual(reads, [fixed_path])
            self.assertNotIn("local_gateway_bearer_token_file", settings)
            self.assertIsInstance(settings["api_key"], _FakeSecretStr)
            self.assertEqual(settings["api_key"].value, "A" * 48)

            rejected_settings = (
                {
                    "base_url": "http://llm-gateway.internal:4010/v1",
                    "local_gateway_bearer_token_file": "/tmp/token",
                },
                {
                    "base_url": "http://localhost:4010/v1",
                    "local_gateway_bearer_token_file": fixed_path,
                },
                {
                    "base_url": "http://llm-gateway.internal:4010/v1",
                    "api_key": "not-permitted",
                    "local_gateway_bearer_token_file": fixed_path,
                },
            )
            for rejected in rejected_settings:
                with self.subTest(settings=rejected):
                    with self.assertRaises(ValueError):
                        factory._inject_local_gateway_credential(
                            dict(rejected),
                            provider="langchain_openai:ChatOpenAI",
                        )
            with self.assertRaises(ValueError):
                factory._inject_local_gateway_credential(
                    {
                        "base_url": "http://llm-gateway.internal:4010/v1",
                        "local_gateway_bearer_token_file": fixed_path,
                    },
                    provider="deerflow.models.claude_provider:ClaudeChatModel",
                )
            self.assertEqual(reads, [fixed_path])
        finally:
            restore()

    def _load_factory_with_isolated_imports(self):
        names = (
            "langchain",
            "langchain.chat_models",
            "pydantic",
            "deerflow",
            "deerflow.config",
            "deerflow.models",
            "deerflow.models.local_gateway_credentials",
            "deerflow.reflection",
            "deerflow.tracing",
            "phase0_local_gateway_factory",
        )
        prior = {name: sys.modules.get(name) for name in names}

        langchain = _module("langchain", package=True)
        chat_models = _module("langchain.chat_models")
        chat_models.BaseChatModel = type("BaseChatModel", (), {})
        pydantic = _module("pydantic")
        pydantic.SecretStr = _FakeSecretStr
        deerflow = _module("deerflow", package=True)
        config = _module("deerflow.config")
        config.get_app_config = lambda: None
        models = _module("deerflow.models", package=True)
        credentials = _module("deerflow.models.local_gateway_credentials")
        credentials.load_local_gateway_bearer_token = lambda _path: "unused"
        reflection = _module("deerflow.reflection")
        reflection.resolve_class = lambda _path, _base: None
        tracing = _module("deerflow.tracing")
        tracing.build_tracing_callbacks = lambda: []
        sys.modules.update(
            {
                "langchain": langchain,
                "langchain.chat_models": chat_models,
                "pydantic": pydantic,
                "deerflow": deerflow,
                "deerflow.config": config,
                "deerflow.models": models,
                "deerflow.models.local_gateway_credentials": credentials,
                "deerflow.reflection": reflection,
                "deerflow.tracing": tracing,
            }
        )
        spec = importlib.util.spec_from_file_location("phase0_local_gateway_factory", FACTORY_PATH)
        assert spec is not None and spec.loader is not None
        factory = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = factory
        spec.loader.exec_module(factory)

        def restore() -> None:
            for name, value in prior.items():
                if value is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = value

        return factory, restore


if __name__ == "__main__":
    unittest.main()
