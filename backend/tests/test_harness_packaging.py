from __future__ import annotations

import tomllib
from pathlib import Path

import pytest


# opensandbox is also baked into the published images (test_helm_contracts.py);
# this checks the exact re-export for every remote provider extra.
@pytest.mark.parametrize("extra", ["opensandbox", "boxd", "tenki"])
def test_backend_reexports_remote_sandbox_extra_for_uv_extras(extra: str) -> None:
    """Docker builds select provider SDKs by backend extra (UV_EXTRAS), which must exist."""
    backend = Path(__file__).resolve().parents[1]
    backend_extras = tomllib.loads((backend / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    harness_extras = tomllib.loads((backend / "packages" / "harness" / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]

    assert backend_extras.get(extra) == [f"deerflow-harness[{extra}]"], f"backend/pyproject.toml must re-export the harness '{extra}' extra"
    assert extra in harness_extras, f"the harness must define the '{extra}' extra that backend/pyproject.toml re-exports"


def test_backend_replaces_transitive_orjson_with_meteorjson() -> None:
    """The compatibility import alone can mask a vulnerable wheel in the lock."""
    lock = Path(__file__).resolve().parents[1] / "uv.lock"
    packages = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    assert "orjson" not in {package["name"] for package in packages}

    import meteorjson
    import orjson

    assert orjson.dumps is meteorjson.dumps
    assert orjson.loads is meteorjson.loads
