"""The skill-creator script loaders must behave exactly like the runtime loader.

``quick_validate.py`` and ``utils.py`` ship standalone copies of
``_UniqueKeySafeLoader`` (the scripts cannot import the harness). This test runs
one matrix of duplicate-key shapes through all three and pins both the
accept/reject outcome and the error message, so the copies cannot drift.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

from deerflow.skills.frontmatter import load_skill_frontmatter

SCRIPTS = Path(__file__).resolve().parents[2] / "skills/public/skill-creator/scripts"


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"skill_creator_parity_{name}", SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # keep __pycache__ out of the committed skill tree
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


_quick_validate = _load_script("quick_validate")
_utils = _load_script("utils")

LOADERS = {
    "runtime": load_skill_frontmatter,
    "quick_validate": lambda text: yaml.load(text, Loader=_quick_validate.UniqueKeySafeLoader),  # noqa: S506
    "utils": lambda text: yaml.load(text, Loader=_utils.UniqueKeySafeLoader),  # noqa: S506
}

CASES = {
    "valid": "a: 1\nb: {c: 2}",
    "top-level": "a: 1\na: 2",
    "nested": "m:\n  x: 1\n  x: 2",
    "flow": "m: {x: 1, x: 2}",
    "in-sequence": "m:\n  - x: 1\n    x: 2",
    "merge-key-repeated": "a: &a {x: 1}\nb: &b {y: 2}\nm:\n  <<: *a\n  <<: *b",
    "merge-source": "m:\n  <<: {x: 1, x: 2}",
    "merge-source-in-sequence": "m:\n  <<: [{x: 1, x: 2}]",
    "merge-source-and-explicit": "m:\n  <<: {x: 1, x: 2}\n  z: a\n  z: b",
    "explicit-and-merge-source": "m:\n  z: a\n  z: b\n  <<: {x: 1, x: 2}",
    "override-merged": "base: &b {owner: team}\nm:\n  <<: *b\n  owner: local",
    "recursive-merge": "p: &p\n  <<: *p",
    "unhashable-key": "? [1, 2]\n: a",
    "equals-key": "=: equals\nb: 1",
}


def _run(loader, text):
    try:
        return ("ok", loader(text))
    except yaml.YAMLError as exc:
        return ("error", str(exc))


@pytest.mark.parametrize("name", sorted(CASES))
@pytest.mark.parametrize("script", ["quick_validate", "utils"])
def test_script_loader_matches_runtime_loader(name, script):
    text = CASES[name]
    assert _run(LOADERS[script], text) == _run(LOADERS["runtime"], text)
