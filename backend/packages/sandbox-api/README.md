# deerflow-sandbox-api

Zero-dependency public contracts and shared remote helpers for [DeerFlow](https://github.com/bytedance/deer-flow) sandbox providers.

External sandbox provider packages can depend on `deerflow-sandbox-api` alone to implement and unit-test providers offline without installing `deerflow-harness`, LangGraph, Pydantic, or `regex`.

## Installation

```bash
pip install deerflow-sandbox-api
```

## Quick Start

All public contracts and helpers are exported from the top-level `deerflow_sandbox_api` module:

```python
from deerflow_sandbox_api import (
    CommandOutput,
    Sandbox,
    SandboxProvider,
    SandboxProviderConfigView,
    SkillProjectionPathsProtocol,
    get_active_provider_config_view,
    use_provider_config_view,
    validate_extra_env,
)
```

In DeerFlow hosts, `get_active_provider_config_view()` is available both inside a provider's constructor during cold start and after initialization. Option containers (mappings, sequences, sets, and `bytearray`/`memoryview` buffers) are deeply frozen into immutable copies; option leaves must be exact immutable stdlib scalars, scalar `Enum` singletons, or `SecretStr`/`SecretBytes`, and unsupported mutable objects raise `TypeError`.

In offline provider tests, bind a synthetic configuration view without reading `config.yaml`:

```python
view = SandboxProviderConfigView(
    provider_id="my-provider",
    factory_path="my_pkg:MySandboxProvider",
    options={"region": "us-east-1"},
    config_fingerprint="test-fp",
)
with use_provider_config_view(view):
    active = get_active_provider_config_view()
```

## Documentation

See the [DeerFlow Sandbox Guide](https://github.com/bytedance/deer-flow/blob/main/docs/guide/sandbox.md) for provider integration and lifecycle details.
