"""Static import boundaries for the standalone harness and the backend."""

import ast
from functools import lru_cache
from pathlib import Path

HARNESS_ROOT = Path(__file__).parent.parent / "packages" / "harness" / "deerflow"
BACKEND_ROOT = Path(__file__).parent.parent
APP_ROOT = BACKEND_ROOT / "app"
EXTENSION_API_ROOT = BACKEND_ROOT / "packages" / "extension-api" / "deerflow_extension_api"
COMMUNITY_ROOT = HARNESS_ROOT / "community"
SANDBOX_ROOT = HARNESS_ROOT / "sandbox"
SANDBOX_CATALOG_PATH = SANDBOX_ROOT / "catalog.py"
_BACKEND_ROOT_RESOLVED = BACKEND_ROOT.resolve()
_HARNESS_PKG_ROOT_RESOLVED = (BACKEND_ROOT / "packages" / "harness").resolve()
_COMMUNITY_ROOT_RESOLVED = COMMUNITY_ROOT.resolve()

BANNED_PREFIXES = ("app.",)

# RFC #10115: prune each dependency as its caller moves to a public API.
PRIVATE_FRAMEWORK_IMPORTS = {
    ("app/channels/manager.py", "langgraph_sdk._async.LangGraphClient"),
    ("app/gateway/hitl_approval.py", "langgraph._internal._constants.NULL_TASK_ID"),
    ("packages/harness/deerflow/models/assistant_payload_replay.py", "langchain_openai.chat_models.base._format_message_content"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils._AsyncHttpxClientWrapper"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils._DEFAULT_CONNECTION_LIMITS"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils._resolve_socket_options"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils._should_bypass_socket_options_for_proxy_env"),
    ("packages/harness/deerflow/models/patched_minimax.py", "langchain_openai.chat_models.base._convert_delta_to_message_chunk"),
    ("packages/harness/deerflow/models/patched_minimax.py", "langchain_openai.chat_models.base._create_usage_metadata"),
    ("packages/harness/deerflow/models/vllm_provider.py", "langchain_openai.chat_models.base._create_usage_metadata"),
    ("packages/harness/deerflow/runtime/checkpoint_state.py", "langgraph._internal._constants.CONFIG_KEY_CHECKPOINTER"),
    ("packages/harness/deerflow/runtime/checkpoint_state.py", "langgraph._internal._constants.NS_END"),
    ("packages/harness/deerflow/runtime/checkpoint_state.py", "langgraph._internal._constants.NS_SEP"),
    ("packages/harness/deerflow/runtime/checkpoint_state.py", "langgraph._internal._constants.NULL_TASK_ID"),
    ("packages/harness/deerflow/runtime/checkpoint_state.py", "langgraph._internal._constants.RESERVED"),
    ("packages/harness/deerflow/runtime/checkpoint_state.py", "langgraph._internal._constants.RESUME"),
    ("packages/harness/deerflow/runtime/checkpoint_state.py", "langgraph.pregel._task_status.read_task_statuses"),
    ("packages/harness/deerflow/runtime/context_compaction.py", "langgraph._internal._constants.ERROR"),
    ("packages/harness/deerflow/runtime/context_compaction.py", "langgraph._internal._constants.ERROR_SOURCE_NODE"),
    ("packages/harness/deerflow/runtime/context_compaction.py", "langgraph._internal._constants.INTERRUPT"),
    ("packages/harness/deerflow/runtime/context_compaction.py", "langgraph._internal._constants.NULL_TASK_ID"),
    ("packages/harness/deerflow/runtime/context_compaction.py", "langgraph._internal._constants.RESUME"),
    ("packages/harness/deerflow/runtime/context_compaction.py", "langgraph._internal._constants.TASKS"),
    ("packages/harness/deerflow/sandbox/lease.py", "langgraph._internal._constants.CONFIG_KEY_CALL"),
    ("packages/harness/deerflow/subagents/checkpoints.py", "langgraph._internal._constants.CONFIG_KEY_CHECKPOINTER"),
    ("packages/harness/deerflow/subagents/checkpoints.py", "langgraph._internal._constants.NS_SEP"),
}

SANDBOX_CONTROL_PLANE_STATIC_MODULES = (
    "packages/harness/deerflow/client.py",
    "packages/harness/deerflow/integrations/lark_cli.py",
    "app/gateway/app.py",
    "app/gateway/deps.py",
    "app/gateway/health.py",
)

BANNED_COMMUNITY_SANDBOX_IMPORT_PREFIXES = (
    "deerflow.community.aio_sandbox",
    "deerflow.community.vefaas_sandbox",
    "deerflow.community.e2b_sandbox",
    "deerflow.community.opensandbox",
    "deerflow.community.boxd_sandbox",
    "deerflow.community.tenki",
    "deerflow.community.boxlite",
)

BANNED_SANDBOX_PROVIDER_STRINGS = (
    "AioSandboxProvider",
    "VeFaaSSandboxProvider",
    "E2BSandboxProvider",
    "OpenSandboxProvider",
    "BoxdSandboxProvider",
    "TenkiSandboxProvider",
    "BoxliteProvider",
    "aio_sandbox",
    "vefaas_sandbox",
    "e2b_sandbox",
    "opensandbox",
    "boxd_sandbox",
    "deerflow.community.tenki",
    "deerflow.community.boxlite",
)

# ``opensandbox`` is both a legacy module marker and a built-in catalog short
# ID. Allow only the exact short-ID literal; module paths and longer strings
# still match the banned marker below.
BARE_SHORT_ID_LITERALS = frozenset({"opensandbox"})


def _collect_imports(filepath: Path) -> list[tuple[int, str]]:
    """Return (line_number, module_path) for every import in *filepath*."""
    source = filepath.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(filepath))
    except SyntaxError:
        return []

    results: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                results.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                results.append((node.lineno, node.module))
    return results


def test_harness_does_not_import_app():
    violations: list[str] = []

    for py_file in sorted(HARNESS_ROOT.rglob("*.py")):
        for lineno, module in _collect_imports(py_file):
            if any(module == prefix.rstrip(".") or module.startswith(prefix) for prefix in BANNED_PREFIXES):
                rel = py_file.relative_to(HARNESS_ROOT.parent.parent.parent)
                violations.append(f"  {rel}:{lineno}  imports {module}")

    assert not violations, "Harness layer must not import from app layer:\n" + "\n".join(violations)


def _matches_banned_community_sandbox_module(module: str) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in BANNED_COMMUNITY_SANDBOX_IMPORT_PREFIXES)


def _docstring_constant_ids(tree: ast.AST) -> set[int]:
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                docstrings.add(id(body[0].value))
    return docstrings


@lru_cache(maxsize=2048)
def _module_name_for_file(filepath: Path) -> tuple[str, bool] | None:
    """Return (module_name, is_package) for *filepath* so relative imports can be resolved."""
    resolved = filepath.resolve()
    for root in (_HARNESS_PKG_ROOT_RESOLVED, _BACKEND_ROOT_RESOLVED):
        try:
            relative = resolved.relative_to(root)
        except ValueError:
            continue
        parts = list(relative.parts)
        break
    else:
        # Self-tests pass synthetic files under tmp_path; infer the package from
        # the deepest recognizable directory segment so a parent path that
        # happens to contain "deerflow" or "app" does not shift the module root.
        parts = list(resolved.parts)
        marker_indexes = [index for index, part in enumerate(parts[:-1]) if part in ("deerflow", "app")]
        if not marker_indexes:
            return None
        parts = parts[marker_indexes[-1] :]
    is_package = parts[-1] == "__init__.py"
    if is_package:
        parts = parts[:-1]
    elif parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(parts), is_package


def _resolve_import_from_base(filepath: Path, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module or ""
    context = _module_name_for_file(filepath)
    if context is None:
        return None
    module_name, is_package = context
    package_parts = module_name.split(".") if is_package else module_name.split(".")[:-1]
    ascents = node.level - 1
    if ascents > len(package_parts):
        return None
    base_parts = package_parts[: len(package_parts) - ascents]
    if node.module:
        base_parts.extend(node.module.split("."))
    return ".".join(base_parts)


def _display_path(filepath: Path) -> str:
    try:
        return filepath.resolve().relative_to(_BACKEND_ROOT_RESOLVED).as_posix()
    except ValueError:
        return filepath.name


def _attribute_chain_paths(node: ast.expr, aliases: dict[str, set[str]], *, require_import: bool = False) -> list[str]:
    attributes: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        attributes.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return []
    roots = sorted(aliases.get(current.id, set() if require_import else {current.id}))
    suffix = list(reversed(attributes))
    return [".".join([root, *suffix]) for root in roots]


def _is_private_segment(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _is_framework_package(root: str) -> bool:
    return root in ("langchain", "langgraph") or root.startswith(("langchain_", "langgraph_"))


def _resolve_dynamic_import_target(name: str, package: str | None) -> str:
    if not name.startswith(".") or not package:
        return name
    dots = len(name) - len(name.lstrip("."))
    tail = name[dots:]
    pkg_parts = package.split(".")
    ascents = dots - 1
    if ascents > len(pkg_parts):
        return name
    base_parts = pkg_parts[: len(pkg_parts) - ascents]
    if tail:
        base_parts.extend(tail.split("."))
    return ".".join(base_parts)


def _literal_fromlist_entries(call: ast.Call) -> list[str]:
    fromlist = call.args[3] if len(call.args) > 3 else next((kw.value for kw in call.keywords if kw.arg == "fromlist"), None)
    if not isinstance(fromlist, (ast.List, ast.Tuple, ast.Set)):
        return []
    return [elt.value for elt in fromlist.elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value and elt.value != "*"]


def _private_framework_imports(filepath: Path) -> dict[str, int]:
    tree = ast.parse(filepath.read_text(encoding="utf-8"), filename=str(filepath))
    aliases: dict[str, set[str]] = {}
    targets: dict[str, int] = {}

    def record(target: str, lineno: int) -> None:
        parts = target.split(".")
        if _is_framework_package(parts[0]) and any(_is_private_segment(part) for part in parts[1:]):
            targets.setdefault(target, lineno)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                record(alias.name, alias.lineno)
                root = alias.name.partition(".")[0]
                aliases.setdefault(alias.asname or root, set()).add(alias.name if alias.asname else root)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            for alias in node.names:
                target = f"{node.module}.{alias.name}"
                record(target, alias.lineno)
                # A from-import can bind a class such as BaseTool. Only follow module-style names.
                if alias.name != "*" and alias.name == alias.name.lower():
                    aliases.setdefault(alias.asname or alias.name, set()).add(target)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and _is_private_segment(node.attr):
            for target in _attribute_chain_paths(node, aliases, require_import=True):
                # Skip member access on a class/constant reached through a module alias (e.g. `tools.BaseTool._...`).
                if all(part == part.lower() for part in target.split(".")[1:-1]):
                    record(target, node.lineno)
        elif isinstance(node, ast.Call):
            name = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "name"), None)
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                func_paths = _attribute_chain_paths(node.func, aliases)
                if "importlib.import_module" in func_paths:
                    pkg_node = node.args[1] if len(node.args) > 1 else next((kw.value for kw in node.keywords if kw.arg == "package"), None)
                    package = pkg_node.value if isinstance(pkg_node, ast.Constant) and isinstance(pkg_node.value, str) else None
                    record(_resolve_dynamic_import_target(name.value, package), node.lineno)
                elif any(path in ("__import__", "builtins.__import__") for path in func_paths):
                    record(name.value, node.lineno)
                    for entry in _literal_fromlist_entries(node):
                        record(f"{name.value}.{entry}", node.lineno)
    return targets


def _private_framework_violations(files: list[Path], allowlist: set[tuple[str, str]]) -> list[str]:
    found = {(_display_path(path), target): line for path in files for target, line in _private_framework_imports(path).items()}
    violations = [f"  {path}:{found[path, target]}  new private dependency: {target}" for path, target in sorted(found.keys() - allowlist)]
    violations.extend(f"  {path}  stale allowlist entry — please prune it: {target}" for path, target in sorted(allowlist - found.keys()))
    return violations


def test_backend_does_not_add_private_framework_imports():
    files = [path for root in (HARNESS_ROOT, APP_ROOT, EXTENSION_API_ROOT) for path in root.rglob("*.py")]
    assert files
    violations = _private_framework_violations(files, PRIVATE_FRAMEWORK_IMPORTS)
    assert not violations, "RFC #10115: use public LangChain and LangGraph APIs and prune removed private dependencies.\n" + "\n".join(violations)


def test_private_framework_guard_allows_public_imports_and_instance_attributes(tmp_path):
    allowed = tmp_path / "allowed.py"
    allowed.write_text(
        "import langgraph_sdk as sdk\n"
        "import langgrapher\n"
        "import langchain_core.tools as tools\n"
        "from langgraph_sdk import __version__ as version\n"
        "from langchain_core.tools import BaseTool\n"
        "from .langgraph_adapter import _helper\n"
        "client = sdk.get_client()\n"
        "client._transport, sdk.__version__, BaseTool._to_args_and_kwargs.__code__, tools.BaseTool._to_args_and_kwargs, langgrapher._helper\n"
        "getattr(client, '_client', None)\n"
        "langgraph_client._state\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(allowed) == {}


def test_private_framework_guard_flags_modules_symbols_and_aliases(tmp_path):
    source = tmp_path / "imports.py"
    source.write_text(
        "import langgraph._internal._constants\n"
        "from langgraph.pregel._task_status import read_task_statuses\n"
        "from langchain_openai.chat_models.base import _create_usage_metadata as usage\n"
        "import langgraph_sdk as sdk\n"
        "sdk._async.LangGraphClient\n"
        "from langchain_core import messages as msg\n"
        "msg.utils._convert()\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(source) == {
        "langgraph._internal._constants": 1,
        "langgraph.pregel._task_status.read_task_statuses": 2,
        "langchain_openai.chat_models.base._create_usage_metadata": 3,
        "langgraph_sdk._async": 5,
        "langchain_core.messages.utils._convert": 7,
    }


def test_private_framework_guard_flags_literal_dynamic_imports(tmp_path):
    source = tmp_path / "dynamic.py"
    source.write_text(
        "import importlib\n"
        "from builtins import __import__ as dyn_import\n"
        "from importlib import import_module as load\n"
        'importlib.import_module("langgraph._internal._constants")\n'
        'load(name="langgraph_sdk._async")\n'
        'load("._internal", package="langgraph")\n'
        '__import__("langchain_extra._private")\n'
        'dyn_import("langgraph.pregel._task_status")\n'
        '__import__("langgraph", fromlist=["_fromlist_private"])\n'
        'dyn_import("langgraph_sdk", None, None, ("_positional_private",))\n'
        '__import__("langgraph", fromlist=["graph", "__version__"])\n'
        'importlib.import_module("langchain_core.messages")\n'
        'other.import_module("langgraph._private")\n',
        encoding="utf-8",
    )
    assert _private_framework_imports(source) == {
        "langgraph._internal._constants": 4,
        "langgraph_sdk._async": 5,
        "langgraph._internal": 6,
        "langchain_extra._private": 7,
        "langgraph.pregel._task_status": 8,
        "langgraph._fromlist_private": 9,
        "langgraph_sdk._positional_private": 10,
    }


def test_private_framework_allowlist_matches_file_and_symbol_and_detects_removals(tmp_path):
    source = tmp_path / "existing.py"
    other = tmp_path / "other.py"
    allowed = {("existing.py", "langgraph._internal._constants.RESUME")}
    source.write_text("from langgraph._internal._constants import RESUME\n", encoding="utf-8")
    assert _private_framework_violations([source], allowed) == []

    source.write_text("from langgraph._internal._constants import TASKS\n", encoding="utf-8")
    other.write_text("from langgraph._internal._constants import RESUME\n", encoding="utf-8")
    violations = _private_framework_violations([source, other], allowed)
    assert len(violations) == 3
    assert any("existing.py:1" in issue and "TASKS" in issue for issue in violations)
    assert any("other.py:1" in issue and "RESUME" in issue for issue in violations)
    assert any("stale allowlist entry" in issue and "existing.py" in issue and "RESUME" in issue for issue in violations)


def _community_sandbox_import_violations(filepath: Path, tree: ast.AST | None = None) -> list[str]:
    if tree is None:
        source = filepath.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(filepath))
    label = _display_path(filepath)
    violations: list[str] = []
    aliases: dict[str, set[str]] = {}
    attribute_nodes: list[ast.Attribute] = []
    nested_attribute_ids: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases.setdefault(alias.asname, set()).add(alias.name)
                else:
                    root = alias.name.split(".")[0]
                    aliases.setdefault(root, set()).add(root)
                if _matches_banned_community_sandbox_module(alias.name):
                    violations.append(f"  {label}:{node.lineno}  imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_import_from_base(filepath, node)
            if base is None:
                continue
            candidates = [base] if base else []
            for alias in node.names:
                target = f"{base}.{alias.name}" if base else alias.name
                candidates.append(target)
                if alias.name != "*":
                    aliases.setdefault(alias.asname or alias.name, set()).add(target)
            for candidate in dict.fromkeys(candidates):
                if candidate and _matches_banned_community_sandbox_module(candidate):
                    violations.append(f"  {label}:{node.lineno}  imports {candidate}")
                    break
        elif isinstance(node, ast.Attribute):
            attribute_nodes.append(node)
            if isinstance(node.value, ast.Attribute):
                nested_attribute_ids.add(id(node.value))

    for node in attribute_nodes:
        if id(node) in nested_attribute_ids:
            continue
        for path in _attribute_chain_paths(node, aliases):
            if _matches_banned_community_sandbox_module(path):
                violations.append(f"  {label}:{node.lineno}  references {path}")
                break

    return violations


def _hardcoded_sandbox_provider_literal_violations(filepath: Path, tree: ast.AST | None = None) -> list[str]:
    if tree is None:
        source = filepath.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(filepath))
    label = _display_path(filepath)
    violations: list[str] = []

    docstrings = _docstring_constant_ids(tree)
    normalized_markers = tuple(marker.lower() for marker in BANNED_SANDBOX_PROVIDER_STRINGS)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in docstrings:
            continue
        if node.value in BARE_SHORT_ID_LITERALS:
            continue
        lowered = node.value.lower()
        for marker, normalized in zip(BANNED_SANDBOX_PROVIDER_STRINGS, normalized_markers):
            if normalized in lowered:
                violations.append(f"  {label}:{node.lineno}  contains {marker!r}")
                break

    return violations


def _hardcoded_sandbox_provider_violations(filepath: Path) -> list[str]:
    source = filepath.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(filepath))
    return _community_sandbox_import_violations(filepath, tree) + _hardcoded_sandbox_provider_literal_violations(filepath, tree)


def _sandbox_control_plane_files() -> list[Path]:
    files = [BACKEND_ROOT / relative_path for relative_path in SANDBOX_CONTROL_PLANE_STATIC_MODULES]
    sandbox_files = [path for path in sorted(SANDBOX_ROOT.rglob("*.py")) if path.resolve() != SANDBOX_CATALOG_PATH.resolve()]
    return sorted({path.resolve(): path for path in [*files, *sandbox_files]}.values())


def _non_community_backend_files() -> list[Path]:
    harness_files = [path for path in sorted(HARNESS_ROOT.rglob("*.py")) if _COMMUNITY_ROOT_RESOLVED not in path.resolve().parents]
    app_files = sorted(APP_ROOT.rglob("*.py"))
    return [*harness_files, *app_files]


def test_core_and_app_modules_do_not_import_community_sandbox_providers():
    files = _non_community_backend_files()
    assert files
    violations: list[str] = []
    for filepath in files:
        violations.extend(_community_sandbox_import_violations(filepath))

    assert not violations, "Core harness (outside community/) and app modules must not import or reference community sandbox provider packages directly:\n" + "\n".join(violations)


def test_sandbox_control_plane_modules_do_not_hardcode_community_sandbox_providers():
    files = _sandbox_control_plane_files()
    assert files
    violations: list[str] = []
    for filepath in files:
        assert filepath.is_file(), filepath
        violations.extend(_hardcoded_sandbox_provider_violations(filepath))

    assert not violations, "Sandbox control-plane and integration modules must route provider-specific behavior through the sandbox catalog instead of hardcoding community sandbox providers:\n" + "\n".join(violations)


def test_sandbox_provider_hardcoding_guard_flags_alias_imports_and_literals(tmp_path):
    allowed = tmp_path / "allowed.py"
    allowed.write_text(
        '"""A docstring may mention AioSandboxProvider without being executable."""\n'
        "from deerflow.community.browser_automation import Browser\n"
        "from deerflow.community import browser_automation\n"
        "BROWSER = browser_automation.Browser\n"
        'SHORT_ID = "aio"\n'
        'OTHER_SHORT_ID = "e2b"\n'
        'OPEN_SANDBOX_SHORT_ID = "opensandbox"\n',
        encoding="utf-8",
    )
    assert _hardcoded_sandbox_provider_violations(allowed) == []

    alias_import = tmp_path / "alias_import.py"
    alias_import.write_text("from deerflow.community import aio_sandbox\n", encoding="utf-8")
    violations = _hardcoded_sandbox_provider_violations(alias_import)
    assert any("deerflow.community.aio_sandbox" in violation for violation in violations)

    direct_import = tmp_path / "direct_import.py"
    direct_import.write_text("from deerflow.community.e2b_sandbox import E2BSandboxProvider\n", encoding="utf-8")
    assert _hardcoded_sandbox_provider_violations(direct_import)

    plain_import = tmp_path / "plain_import.py"
    plain_import.write_text("import deerflow.community.aio_sandbox\n", encoding="utf-8")
    violations = _hardcoded_sandbox_provider_violations(plain_import)
    assert any("deerflow.community.aio_sandbox" in violation for violation in violations)

    relative_import = tmp_path / "deerflow" / "sandbox" / "prewarm.py"
    relative_import.parent.mkdir(parents=True)
    relative_import.write_text("from ..community import aio_sandbox\n", encoding="utf-8")
    violations = _hardcoded_sandbox_provider_violations(relative_import)
    assert any("deerflow.community.aio_sandbox" in violation for violation in violations)

    nested_relative_import = tmp_path / "deerflow" / "outer" / "deerflow" / "sandbox" / "prewarm.py"
    nested_relative_import.parent.mkdir(parents=True)
    nested_relative_import.write_text("from ..community import aio_sandbox\n", encoding="utf-8")
    violations = _hardcoded_sandbox_provider_violations(nested_relative_import)
    assert any("deerflow.community.aio_sandbox" in violation for violation in violations)

    attribute_chain = tmp_path / "attribute_chain.py"
    attribute_chain.write_text(
        "from deerflow import community\nfrom deerflow import community as community_pkg\nPROVIDER = community.aio_sandbox.AioSandboxProvider\nOTHER = community_pkg.e2b_sandbox.E2BSandboxProvider\n",
        encoding="utf-8",
    )
    violations = _hardcoded_sandbox_provider_violations(attribute_chain)
    assert any("deerflow.community.aio_sandbox" in violation for violation in violations)
    assert any("deerflow.community.e2b_sandbox" in violation for violation in violations)

    shadowed_alias = tmp_path / "shadowed_alias.py"
    shadowed_alias.write_text(
        "def first():\n    from deerflow import community as pkg\n    return pkg.tenki.TenkiSandboxProvider\n\ndef second():\n    from deerflow import config as pkg\n    return pkg.sandbox_config\n",
        encoding="utf-8",
    )
    violations = _community_sandbox_import_violations(shadowed_alias)
    assert any("deerflow.community.tenki" in violation for violation in violations)

    boxlite_literal = tmp_path / "boxlite_literal.py"
    boxlite_literal.write_text('PROVIDER = "BoxliteProvider"\n', encoding="utf-8")
    violations = _hardcoded_sandbox_provider_violations(boxlite_literal)
    assert any("BoxliteProvider" in violation for violation in violations)

    opensandbox_module = tmp_path / "opensandbox_module.py"
    opensandbox_module.write_text('MODULE = "deerflow.community.opensandbox.provider"\n', encoding="utf-8")
    violations = _hardcoded_sandbox_provider_violations(opensandbox_module)
    assert any("opensandbox" in violation for violation in violations)
