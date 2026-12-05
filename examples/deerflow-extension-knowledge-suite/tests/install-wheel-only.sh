#!/usr/bin/env bash
# Disposable container only. Do not run against an operator virtualenv.
set -euo pipefail
test -f /.dockerenv
test "${KNOWLEDGE_SUITE_ISOLATED_TEST:-}" = 1
py=/app/backend/.venv/bin/python
uv pip uninstall --python "$py"     deerflow-extension-knowledge-center deerflow-extension-knowledge-platform     deerflow-extension-knowledge-management deerflow-extension-weknora
uv pip install --python "$py" --offline --no-deps /wheel/*.whl
"$py" - <<'PY'
from importlib.metadata import distributions
from importlib.util import find_spec
legacy = {"deerflow-extension-knowledge-center", "deerflow-extension-knowledge-platform", "deerflow-extension-knowledge-management", "deerflow-extension-weknora"}
installed = {item.metadata["Name"].lower().replace("_","-") for item in distributions() if item.metadata["Name"]}
assert not (legacy & installed), (legacy & installed)
assert all(find_spec(name.replace("-", "_")) is None for name in legacy)
assert "deerflow-extension-knowledge-suite" in installed
print("Verified: unified distribution installed, all four legacy distributions AND import roots absent.")
PY
