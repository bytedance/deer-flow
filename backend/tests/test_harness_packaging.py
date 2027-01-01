from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement


def test_standalone_studio_is_optional() -> None:
    backend = Path(__file__).resolve().parents[1]
    workspace = tomllib.loads((backend / "pyproject.toml").read_text(encoding="utf-8"))
    harness = tomllib.loads((backend / "packages" / "harness" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    studio = {"langgraph-api>=0.8.1", "langgraph-cli>=0.4.24", "langgraph-runtime-inmem>=0.30.0"}
    names = {Requirement(dep).name for dep in studio}

    for project in (harness, workspace["project"]):
        assert names.isdisjoint(Requirement(dep).name for dep in project["dependencies"])
    assert set(harness["optional-dependencies"]["studio"]) == studio
    assert workspace["project"]["optional-dependencies"]["studio"] == ["deerflow-harness[studio]"]
    assert studio <= set(workspace["dependency-groups"]["dev"])


def test_boxlite_is_optional_harness_dependency() -> None:
    """BoxLite should not make core harness installs platform-dependent."""
    pyproject_path = Path(__file__).resolve().parents[1] / "packages" / "harness" / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    core_dependencies = pyproject["project"]["dependencies"]
    optional_dependencies = pyproject["project"]["optional-dependencies"]

    assert not any(dep.startswith("boxlite") for dep in core_dependencies)
    assert any(dep.startswith("boxlite>=0.9.7") for dep in optional_dependencies["boxlite"])


def test_opensandbox_is_optional_harness_dependency() -> None:
    """OpenSandbox should be installed only when its provider is selected."""
    pyproject_path = Path(__file__).resolve().parents[1] / "packages" / "harness" / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    core_dependencies = pyproject["project"]["dependencies"]
    optional_dependencies = pyproject["project"]["optional-dependencies"]

    assert not any(dep.startswith("opensandbox") for dep in core_dependencies)
    assert optional_dependencies["opensandbox"] == ["opensandbox>=1.1.0,<2.0.0"]


def test_boxd_is_optional_harness_dependency() -> None:
    """The boxd SDK should be installed only when its provider is selected."""
    pyproject_path = Path(__file__).resolve().parents[1] / "packages" / "harness" / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    core_dependencies = pyproject["project"]["dependencies"]
    optional_dependencies = pyproject["project"]["optional-dependencies"]

    assert not any(dep.startswith("boxd") for dep in core_dependencies)
    assert optional_dependencies["boxd"] == ["boxd>=0.3.2"]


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
