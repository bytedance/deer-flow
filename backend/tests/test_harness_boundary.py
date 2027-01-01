"""Static import boundaries for the standalone harness and the backend."""

import ast
import importlib.machinery
import importlib.util
from collections.abc import Callable
from dataclasses import dataclass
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


def _has_nonempty_fromlist(call: ast.Call) -> bool:
    fromlist = call.args[3] if len(call.args) > 3 else next((kw.value for kw in call.keywords if kw.arg == "fromlist"), None)
    if fromlist is None:
        return False
    if isinstance(fromlist, ast.Constant):
        return bool(fromlist.value)
    if isinstance(fromlist, (ast.List, ast.Tuple, ast.Set)):
        return bool(fromlist.elts)
    return True


def _is_relative_builtin_import(call: ast.Call) -> bool:
    level = call.args[4] if len(call.args) > 4 else next((kw.value for kw in call.keywords if kw.arg == "level"), None)
    return isinstance(level, ast.Constant) and isinstance(level.value, int) and level.value > 0


@lru_cache(maxsize=4096)
def _module_path_status(dotted: str) -> bool | None:
    """Classify *dotted* without importing submodules.

    Returns ``True`` when the top-level package is installed and *dotted* resolves
    to a module/package on disk, ``False`` when the package is installed and
    *dotted* is not a module/package (e.g. a class or instance like ``logger``),
    and ``None`` when the top-level package is not installed in this environment.
    """
    parts = dotted.split(".")
    if not parts or any(not part or part == "__pycache__" for part in parts):
        return False
    try:
        spec = importlib.util.find_spec(parts[0])
    except (ImportError, ValueError):
        return None
    if spec is None:
        return None
    if len(parts) == 1:
        return True
    search_dirs = [Path(location) for location in (spec.submodule_search_locations or ())]
    if not search_dirs:
        return False
    ext_suffixes = tuple(importlib.machinery.EXTENSION_SUFFIXES)
    for index, part in enumerate(parts[1:], start=1):
        is_last = index == len(parts) - 1
        next_dirs: list[Path] = []
        found_leaf = False
        for directory in search_dirs:
            pkg_dir = directory / part
            if pkg_dir.is_dir():
                if (pkg_dir / "__init__.py").is_file() or any(child.name != "__pycache__" and (child.is_dir() or child.suffix == ".py" or child.name.endswith(ext_suffixes)) for child in pkg_dir.iterdir()):
                    next_dirs.append(pkg_dir)
            if is_last and ((directory / f"{part}.py").is_file() or any((directory / f"{part}{ext}").is_file() for ext in ext_suffixes)):
                found_leaf = True
        if is_last:
            return bool(next_dirs) or found_leaf
        if not next_dirs:
            return False
        search_dirs = next_dirs
    return False


def _bound_target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for elt in target.elts for name in _bound_target_names(elt)]
    if isinstance(target, ast.Starred):
        return _bound_target_names(target.value)
    return []


def _pattern_bound_names(pattern: ast.pattern) -> list[str]:
    names: list[str] = []
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            names.append(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.append(node.rest)
    return names


def _param_names(args: ast.arguments) -> list[str]:
    names = [arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    if args.vararg:
        names.append(args.vararg.arg)
    if args.kwarg:
        names.append(args.kwarg.arg)
    return names


def _assignment_pairs(target: ast.AST, value: ast.expr) -> list[tuple[str, ast.expr]]:
    if isinstance(target, ast.Name):
        return [(target.id, value)]
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts):
        return [pair for t_elt, v_elt in zip(target.elts, value.elts) for pair in _assignment_pairs(t_elt, v_elt)]
    return []


@dataclass
class _ScopeFrame:
    kind: str  # "module", "function", "class"
    names: dict[str, set[str]]
    modules: dict[str, set[str]]
    globals_: set[str]
    nonlocals_: set[str]
    locals_: set[str]
    deferred: list[tuple[str, list[ast.AST], list[str]]]

    def snapshot(self) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        return (
            {k: set(v) for k, v in self.names.items()},
            {k: set(v) for k, v in self.modules.items()},
        )

    def restore(self, state: tuple[dict[str, set[str]], dict[str, set[str]]]) -> None:
        self.names = {k: set(v) for k, v in state[0].items()}
        self.modules = {k: set(v) for k, v in state[1].items()}


def _always_terminates(stmts: list[ast.stmt]) -> bool:
    if not stmts:
        return False
    last = stmts[-1]
    if isinstance(last, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
        return True
    if isinstance(last, ast.If):
        return bool(last.orelse) and _always_terminates(last.body) and _always_terminates(last.orelse)
    return False


def _merge_states(
    states: list[tuple[dict[str, set[str]], dict[str, set[str]]]],
    *,
    default_name: Callable[[str], set[str]] | None = None,
    default_module: Callable[[str], set[str]] | None = None,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    merged_names: dict[str, set[str]] = {}
    merged_modules: dict[str, set[str]] = {}
    all_name_keys = {key for names, _ in states for key in names}
    all_mod_keys = {key for _, modules in states for key in modules}
    for key in all_name_keys:
        fallback = default_name(key) if default_name is not None else set()
        merged_names[key] = set().union(*(names[key] if key in names else fallback for names, _ in states))
    for key in all_mod_keys:
        fallback = default_module(key) if default_module is not None else set()
        merged_modules[key] = set().union(*(modules[key] if key in modules else fallback for _, modules in states))
    return merged_names, merged_modules


class _PrivateFrameworkScanner(ast.NodeVisitor):
    """Intraprocedural AST guard for private LangChain/LangGraph imports.

    Covers static/dynamic imports with literal module strings, lexical scopes
    (module/function/class/lambda/comprehension, ``global``/``nonlocal``),
    disk-verified module paths (with lowercase fallback for uninstalled extras),
    and intraprocedural control flow. Intentionally out of scope: interprocedural
    dataflow, container/object attribute mutation, and non-literal dynamic names.
    """

    _DYNAMIC_IMPORT_FUNCS = frozenset({"importlib.import_module", "__import__", "builtins.__import__"})

    def __init__(self) -> None:
        self.targets: dict[str, int] = {}
        self._scopes: list[_ScopeFrame] = []
        self._break_exits: list[tuple[int, list[tuple[dict[str, set[str]], dict[str, set[str]]]]]] = []
        self._except_entries: list[tuple[int, list[tuple[dict[str, set[str]], dict[str, set[str]]]]]] = []

    def _record_except_state(self) -> None:
        depth = len(self._scopes)
        for scope_depth, states in self._except_entries:
            if scope_depth == depth:
                states.append(self._scopes[-1].snapshot())

    def _defer_callable(self, body: list[ast.AST], params: list[str]) -> None:
        owner = next(frame for frame in reversed(self._scopes) if frame.kind != "class")
        owner.deferred.append(("function", body, params))

    def _record(self, target: str, lineno: int) -> None:
        parts = target.split(".")
        if _is_framework_package(parts[0]) and any(_is_private_segment(part) for part in parts[1:]):
            self.targets.setdefault(target, lineno)

    def _merge_frame_states(self, states: list[tuple[dict[str, set[str]], dict[str, set[str]]]]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        frame = self._scopes[-1]

        def fallback(key: str, *, modules_only: bool) -> set[str]:
            if key in frame.globals_:
                mod_table = self._scopes[0].modules if modules_only else self._scopes[0].names
                return mod_table.get(key, set() if modules_only else {key})
            if key in frame.nonlocals_:
                return self._lookup_outer_nonlocal(len(self._scopes) - 1, key, modules_only=modules_only)
            return set()

        return _merge_states(
            states,
            default_name=lambda key: fallback(key, modules_only=False),
            default_module=lambda key: fallback(key, modules_only=True),
        )

    def _lookup_outer_nonlocal(self, start_idx: int, name: str, *, modules_only: bool) -> set[str]:
        outer_idx = start_idx - 1
        while outer_idx > 0:
            outer = self._scopes[outer_idx]
            if outer.kind == "function":
                outer_table = outer.modules if modules_only else outer.names
                if name in outer_table:
                    return outer_table[name]
                if name in outer.locals_:
                    return set()
            outer_idx -= 1
        return set()

    def _lookup(self, name: str, *, modules_only: bool) -> set[str]:
        idx = len(self._scopes) - 1
        while idx >= 0:
            frame = self._scopes[idx]
            table = frame.modules if modules_only else frame.names
            if name in table:
                return table[name]
            if name in frame.globals_:
                module_frame = self._scopes[0]
                module_table = module_frame.modules if modules_only else module_frame.names
                return module_table.get(name, set() if modules_only else {name})
            if name in frame.nonlocals_:
                return self._lookup_outer_nonlocal(idx, name, modules_only=modules_only)
            if frame.kind == "function" and name in frame.locals_:
                return set()
            idx -= 1
            while idx > 0 and self._scopes[idx].kind == "class":
                idx -= 1
        return set() if modules_only else {name}

    def _resolve_name_paths(self, node: ast.expr) -> list[str]:
        if isinstance(node, ast.NamedExpr):
            return self._resolve_name_paths(node.value)
        if isinstance(node, ast.IfExp):
            return sorted(set(self._resolve_name_paths(node.body)) | set(self._resolve_name_paths(node.orelse)))
        if isinstance(node, ast.BoolOp):
            return sorted(set().union(*(self._resolve_name_paths(value) for value in node.values)))
        attrs: list[str] = []
        current: ast.AST = node
        while isinstance(current, ast.Attribute):
            attrs.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            roots = sorted(self._lookup(current.id, modules_only=False))
        elif isinstance(current, (ast.IfExp, ast.BoolOp, ast.NamedExpr)):
            roots = self._resolve_name_paths(current)
        else:
            return []
        suffix = list(reversed(attrs))
        return [".".join([root, *suffix]) for root in roots]

    def _dynamic_import_return_modules(self, call: ast.Call) -> set[str]:
        name = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "name"), None)
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value):
            return set()
        func_paths = self._resolve_name_paths(call.func)
        if "importlib.import_module" in func_paths:
            pkg_node = call.args[1] if len(call.args) > 1 else next((kw.value for kw in call.keywords if kw.arg == "package"), None)
            package = pkg_node.value if isinstance(pkg_node, ast.Constant) and isinstance(pkg_node.value, str) else None
            return {_resolve_dynamic_import_target(name.value, package)}
        if any(path in ("__import__", "builtins.__import__") for path in func_paths) and not _is_relative_builtin_import(call):
            return {name.value if _has_nonempty_fromlist(call) else name.value.partition(".")[0]}
        return set()

    def _resolve_module_expr(self, node: ast.expr) -> set[str]:
        if isinstance(node, ast.NamedExpr):
            return self._resolve_module_expr(node.value)
        if isinstance(node, ast.IfExp):
            return self._resolve_module_expr(node.body) | self._resolve_module_expr(node.orelse)
        if isinstance(node, ast.BoolOp):
            return set().union(*(self._resolve_module_expr(value) for value in node.values))
        attrs: list[str] = []
        current: ast.AST = node
        while isinstance(current, ast.Attribute):
            attrs.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            roots = self._lookup(current.id, modules_only=True)
        elif isinstance(current, ast.Call):
            roots = self._dynamic_import_return_modules(current)
        elif isinstance(current, (ast.IfExp, ast.BoolOp, ast.NamedExpr)):
            roots = self._resolve_module_expr(current)
        else:
            return set()
        if not attrs:
            return set(roots)
        suffix = list(reversed(attrs))
        resolved: set[str] = set()
        for root in roots:
            candidate = ".".join([root, *suffix])
            status = _module_path_status(candidate)
            if status is True or (status is None and all(part == part.lower() for part in suffix)):
                resolved.add(candidate)
        return resolved

    def _scan_scope_declarations(self, nodes: list[ast.AST], *, initial_locals: list[str] | None = None) -> tuple[set[str], set[str], set[str]]:
        globals_: set[str] = set()
        nonlocals_: set[str] = set()
        locals_: set[str] = set(initial_locals or ())

        def walk_shallow(node: ast.AST) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                locals_.add(node.name)
                return
            if isinstance(node, ast.Lambda):
                return
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                if node.generators:
                    walk_shallow(node.generators[0].iter)
                return
            if isinstance(node, ast.Global):
                globals_.update(node.names)
                return
            if isinstance(node, ast.Nonlocal):
                nonlocals_.update(node.names)
                return
            if isinstance(node, ast.Import):
                for alias in node.names:
                    locals_.add(alias.asname or alias.name.partition(".")[0])
                return
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        locals_.add(alias.asname or alias.name)
                return
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    locals_.update(_bound_target_names(target))
            elif isinstance(node, ast.AnnAssign):
                locals_.update(_bound_target_names(node.target))
            elif isinstance(node, ast.NamedExpr):
                locals_.add(node.target.id)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                locals_.update(_bound_target_names(node.target))
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        locals_.update(_bound_target_names(item.optional_vars))
            elif isinstance(node, ast.ExceptHandler) and node.name:
                locals_.add(node.name)
            elif isinstance(node, ast.MatchAs) and node.name:
                locals_.add(node.name)
            elif isinstance(node, ast.MatchStar) and node.name:
                locals_.add(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                locals_.add(node.rest)

            for child in ast.iter_child_nodes(node):
                walk_shallow(child)

        for stmt in nodes:
            walk_shallow(stmt)
        locals_ -= globals_ | nonlocals_
        return globals_, nonlocals_, locals_

    def _bind_non_module(self, name: str) -> None:
        frame = self._scopes[-1]
        frame.names[name] = set()
        frame.modules[name] = set()
        self._record_except_state()

    def _bind_expression(self, name: str, value: ast.expr) -> None:
        frame = self._scopes[-1]
        resolved_mods = self._resolve_module_expr(value)
        func_paths = {p for p in self._resolve_name_paths(value) if p in self._DYNAMIC_IMPORT_FUNCS}
        frame.modules[name] = set(resolved_mods)
        frame.names[name] = resolved_mods | func_paths
        self._record_except_state()

    def _visit_scope(self, kind: str, nodes: list[ast.AST], *, initial_locals: list[str] | None = None) -> None:
        globals_, nonlocals_, locals_ = self._scan_scope_declarations(nodes, initial_locals=initial_locals)
        names = {local: set() for local in initial_locals or ()}
        modules = {local: set() for local in initial_locals or ()}
        frame = _ScopeFrame(kind=kind, names=names, modules=modules, globals_=globals_, nonlocals_=nonlocals_, locals_=locals_, deferred=[])
        self._scopes.append(frame)
        try:
            for node in nodes:
                self.visit(node)
            for child_kind, child_body, child_locals in frame.deferred:
                self._visit_scope(child_kind, child_body, initial_locals=child_locals)
        finally:
            self._scopes.pop()

    def visit_Module(self, node: ast.Module) -> None:
        self._visit_scope("module", list(node.body))

    def visit_Import(self, node: ast.Import) -> None:
        frame = self._scopes[-1]
        for alias in node.names:
            self._record(alias.name, alias.lineno)
            root = alias.name.partition(".")[0]
            bound = alias.asname or root
            target = alias.name if alias.asname else root
            frame.names[bound] = {target}
            frame.modules[bound] = {target}
        self._record_except_state()

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        frame = self._scopes[-1]
        if node.level:
            for alias in node.names:
                if alias.name != "*":
                    self._bind_non_module(alias.asname or alias.name)
            return
        for alias in node.names:
            target = f"{node.module}.{alias.name}"
            self._record(target, alias.lineno)
            if alias.name == "*":
                continue
            bound = alias.asname or alias.name
            frame.names[bound] = {target}
            status = _module_path_status(target)
            if status is True or (status is None and alias.name == alias.name.lower()):
                frame.modules[bound] = {target}
            else:
                frame.modules[bound] = set()
        self._record_except_state()

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        resolved_pairs: list[tuple[str, set[str], set[str]]] = []
        paired_names: set[str] = set()
        for target in node.targets:
            for name, expr in _assignment_pairs(target, node.value):
                mods = self._resolve_module_expr(expr)
                funcs = {p for p in self._resolve_name_paths(expr) if p in self._DYNAMIC_IMPORT_FUNCS}
                resolved_pairs.append((name, mods, mods | funcs))
                paired_names.add(name)
        for target in node.targets:
            for name in _bound_target_names(target):
                if name not in paired_names:
                    self._bind_non_module(name)
            if not isinstance(target, ast.Name):
                self.visit(target)
        frame = self._scopes[-1]
        for name, mods, all_names in resolved_pairs:
            frame.modules[name] = mods
            frame.names[name] = all_names
        if resolved_pairs:
            self._record_except_state()

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.annotation)
        if node.value is None:
            if not isinstance(node.target, ast.Name):
                self.visit(node.target)
            return
        self.visit(node.value)
        if isinstance(node.target, ast.Name):
            self._bind_expression(node.target.id, node.value)
        else:
            for name in _bound_target_names(node.target):
                self._bind_non_module(name)
            self.visit(node.target)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self.visit(node.target)
        self.visit(node.value)
        if isinstance(node.target, ast.Name):
            self._bind_non_module(node.target.id)

    def visit_Delete(self, node: ast.Delete) -> None:
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._bind_non_module(target.id)
            else:
                self.visit(target)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        self._bind_expression(node.target.id, node.value)

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        frame = self._scopes[-1]
        before = frame.snapshot()
        for stmt in node.body:
            self.visit(stmt)
        after_body = frame.snapshot()
        frame.restore(before)
        for stmt in node.orelse:
            self.visit(stmt)
        after_else = frame.snapshot()
        live: list[tuple[dict[str, set[str]], dict[str, set[str]]]] = []
        if not _always_terminates(node.body):
            live.append(after_body)
        if not _always_terminates(node.orelse):
            live.append(after_else)
        frame.restore(self._merge_frame_states(live) if live else before)

    def visit_Break(self, node: ast.Break) -> None:
        if self._break_exits and self._break_exits[-1][0] == len(self._scopes):
            self._break_exits[-1][1].append(self._scopes[-1].snapshot())

    def _visit_loop(self, header_expr: ast.expr, target: ast.AST | None, body: list[ast.stmt], orelse: list[ast.stmt]) -> None:
        self.visit(header_expr)
        frame = self._scopes[-1]
        before = frame.snapshot()
        breaks: list[tuple[dict[str, set[str]], dict[str, set[str]]]] = []
        self._break_exits.append((len(self._scopes), breaks))
        try:
            for _ in range(2):
                if target is None:
                    self.visit(header_expr)
                else:
                    for name in _bound_target_names(target):
                        self._bind_non_module(name)
                    if not isinstance(target, ast.Name):
                        self.visit(target)
                for stmt in body:
                    self.visit(stmt)
                frame.restore(self._merge_frame_states([before, frame.snapshot()]))
        finally:
            self._break_exits.pop()
        for stmt in orelse:
            self.visit(stmt)
        if breaks:
            exits = list(breaks)
            if not _always_terminates(orelse):
                exits.append(frame.snapshot())
            frame.restore(self._merge_frame_states(exits))

    def visit_For(self, node: ast.For) -> None:
        self._visit_loop(node.iter, node.target, node.body, node.orelse)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_loop(node.iter, node.target, node.body, node.orelse)

    def visit_While(self, node: ast.While) -> None:
        self._visit_loop(node.test, None, node.body, node.orelse)

    def _visit_with(self, items: list[ast.withitem], body: list[ast.stmt]) -> None:
        for item in items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                for name in _bound_target_names(item.optional_vars):
                    self._bind_non_module(name)
                if not isinstance(item.optional_vars, ast.Name):
                    self.visit(item.optional_vars)
        for stmt in body:
            self.visit(stmt)

    def visit_With(self, node: ast.With) -> None:
        self._visit_with(node.items, node.body)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._visit_with(node.items, node.body)

    def _replay_finally(
        self,
        finalbody: list[ast.stmt],
        start_state: tuple[dict[str, set[str]], dict[str, set[str]]],
    ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        frame = self._scopes[-1]
        owner = next(scope for scope in reversed(self._scopes) if scope.kind != "class")
        deferred_len = len(owner.deferred)
        saved_breaks = self._break_exits
        saved_excepts = self._except_entries
        self._break_exits = []
        self._except_entries = []
        try:
            frame.restore(start_state)
            for stmt in finalbody:
                self.visit(stmt)
            return frame.snapshot()
        finally:
            del owner.deferred[deferred_len:]
            self._break_exits = saved_breaks
            self._except_entries = saved_excepts

    def _visit_try(self, node: ast.Try | ast.TryStar) -> None:
        frame = self._scopes[-1]
        before = frame.snapshot()
        active_breaks = self._break_exits[-1][1] if self._break_exits and self._break_exits[-1][0] == len(self._scopes) else None
        breaks_start = len(active_breaks) if active_breaks is not None else 0
        try_states: list[tuple[dict[str, set[str]], dict[str, set[str]]]] = [before]
        self._except_entries.append((len(self._scopes), try_states))
        try:
            for stmt in node.body:
                self.visit(stmt)
                try_states.append(frame.snapshot())
        finally:
            self._except_entries.pop()
        after_try = frame.snapshot()
        handler_entry = self._merge_frame_states([*try_states, after_try])
        all_exits: list[tuple[dict[str, set[str]], dict[str, set[str]]]] = [after_try]
        live_exits: list[tuple[dict[str, set[str]], dict[str, set[str]]]] = []
        for handler in node.handlers:
            frame.restore(handler_entry)
            if handler.type is not None:
                self.visit(handler.type)
            if handler.name:
                self._bind_non_module(handler.name)
            for stmt in handler.body:
                self.visit(stmt)
            snap = frame.snapshot()
            all_exits.append(snap)
            if not _always_terminates(handler.body):
                live_exits.append(snap)
        frame.restore(after_try)
        for stmt in node.orelse:
            self.visit(stmt)
        else_snap = frame.snapshot()
        all_exits.append(else_snap)
        if not (_always_terminates(node.body) or _always_terminates(node.orelse)):
            live_exits.append(else_snap)
        normal_state = self._merge_frame_states(live_exits) if live_exits else before
        if node.finalbody:
            # Scan cleanup against exceptional/terminating exits too, then
            # propagate pending break exits and normally continuing bindings through finally.
            breaks_before_finally = len(active_breaks) if active_breaks is not None else 0
            frame.restore(self._merge_frame_states([handler_entry, *all_exits]))
            for stmt in node.finalbody:
                self.visit(stmt)
            if active_breaks is not None and breaks_before_finally > breaks_start:
                pending_breaks = active_breaks[breaks_start:breaks_before_finally]
                if _always_terminates(node.finalbody):
                    del active_breaks[breaks_start:breaks_before_finally]
                else:
                    post_break = self._replay_finally(node.finalbody, self._merge_frame_states(pending_breaks))
                    active_breaks[breaks_start:breaks_before_finally] = [post_break]
            if live_exits:
                frame.restore(self._replay_finally(node.finalbody, normal_state))
            else:
                frame.restore(before)
        else:
            frame.restore(normal_state)

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_try(node)

    def visit_TryStar(self, node: ast.TryStar) -> None:
        self._visit_try(node)

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        frame = self._scopes[-1]
        before = frame.snapshot()
        exits: list[tuple[dict[str, set[str]], dict[str, set[str]]]] = []
        exhaustive = False
        for case in node.cases:
            frame.restore(before)
            self.visit(case.pattern)
            for name in _pattern_bound_names(case.pattern):
                self._bind_non_module(name)
            if case.guard is not None:
                self.visit(case.guard)
            elif isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None:
                exhaustive = True
            for stmt in case.body:
                self.visit(stmt)
            if not _always_terminates(case.body):
                exits.append(frame.snapshot())
        if not exhaustive:
            exits.append(before)
        frame.restore(self._merge_frame_states(exits) if exits else before)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for type_param in getattr(node, "type_params", ()):
            self.visit(type_param)
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self.visit(default)
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg):
            if arg is not None and arg.annotation is not None:
                self.visit(arg.annotation)
        if node.returns is not None:
            self.visit(node.returns)
        self._bind_non_module(node.name)
        self._defer_callable(list(node.body), _param_names(node.args))

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for type_param in getattr(node, "type_params", ()):
            self.visit(type_param)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword)
        self._bind_non_module(node.name)
        self._visit_scope("class", list(node.body))

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self.visit(default)
        self._defer_callable([node.body], _param_names(node.args))

    def _visit_comprehension(self, generators: list[ast.comprehension], elements: list[ast.AST]) -> None:
        if generators:
            self.visit(generators[0].iter)
        comp_locals = [name for gen in generators for name in _bound_target_names(gen.target)]
        body: list[ast.AST] = []
        for idx, gen in enumerate(generators):
            if idx > 0:
                body.append(gen.iter)
            body.extend(gen.ifs)
        body.extend(elements)
        self._visit_scope("function", body, initial_locals=comp_locals)

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, [node.key, node.value])

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if _is_private_segment(node.attr):
            for module_path in sorted(self._resolve_module_expr(node.value)):
                self._record(f"{module_path}.{node.attr}", node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "name"), None)
        if isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value:
            func_paths = self._resolve_name_paths(node.func)
            if "importlib.import_module" in func_paths:
                pkg_node = node.args[1] if len(node.args) > 1 else next((kw.value for kw in node.keywords if kw.arg == "package"), None)
                package = pkg_node.value if isinstance(pkg_node, ast.Constant) and isinstance(pkg_node.value, str) else None
                self._record(_resolve_dynamic_import_target(name.value, package), node.lineno)
            elif any(path in ("__import__", "builtins.__import__") for path in func_paths) and not _is_relative_builtin_import(node):
                self._record(name.value, node.lineno)
                for entry in _literal_fromlist_entries(node):
                    self._record(f"{name.value}.{entry}", node.lineno)
        self.generic_visit(node)


def _private_framework_imports(filepath: Path) -> dict[str, int]:
    tree = ast.parse(filepath.read_text(encoding="utf-8"), filename=str(filepath))
    scanner = _PrivateFrameworkScanner()
    scanner.visit(tree)
    return scanner.targets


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
        "import langchain_core.messages.utils as utils\n"
        "import langchain_core.tools as tools\n"
        "from langgraph_sdk import __version__ as version\n"
        "from langchain_core.messages.utils import logger\n"
        "from langchain_core.tools import BaseTool\n"
        "from .langgraph_adapter import _helper\n"
        "client = sdk.get_client()\n"
        "client._transport, sdk.__version__, BaseTool._to_args_and_kwargs.__code__, tools.BaseTool._to_args_and_kwargs, langgrapher._helper\n"
        "logger._log, utils.logger._log\n"
        "getattr(client, '_client', None)\n"
        "langgraph_client._state\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(allowed) == {}


def test_private_framework_guard_resolves_aliases_within_lexical_scopes(tmp_path):
    scoped = tmp_path / "scoped.py"
    scoped.write_text(
        "import langgraph as outer\n"
        "def uses_langgraph():\n"
        "    import langgraph as pkg\n"
        "    return pkg\n"
        "def uses_os():\n"
        "    import os as pkg\n"
        "    return pkg._exit\n"
        "def shadows_with_param(outer):\n"
        "    return outer._private\n"
        "def shadows_with_local():\n"
        "    outer = object()\n"
        "    return outer._private\n"
        "class Scope:\n"
        "    import langgraph as cls_pkg\n"
        "    def method(self):\n"
        "        return cls_pkg._private\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(scoped) == {}

    leak = tmp_path / "leak.py"
    leak.write_text(
        "import langgraph as outer\ndef inner():\n    return outer._internal\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(leak) == {"langgraph._internal": 3}

    rebound = tmp_path / "rebound.py"
    rebound.write_text(
        "import langgraph_sdk as client\nclient = client.get_client()\nclient._transport\nimport langgraph_sdk as deleted\ndel deleted\ndeleted._transport\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(rebound) == {}

    global_hit = tmp_path / "global_hit.py"
    global_hit.write_text(
        "import langchain_openai.chat_models.base as pkg\ndef outer():\n    import os as pkg\n    def inner():\n        global pkg\n        return pkg._create_usage_metadata\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(global_hit) == {"langchain_openai.chat_models.base._create_usage_metadata": 6}

    global_safe = tmp_path / "global_safe.py"
    global_safe.write_text(
        "import os as pkg\ndef outer():\n    import langchain_openai.chat_models.base as pkg\n    def inner():\n        global pkg\n        return pkg._exit\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(global_safe) == {}

    optional_pkg = tmp_path / "optional_pkg.py"
    optional_pkg.write_text(
        "from langchain_optional import chat_models as models\nfrom langchain_optional import ChatModel\nimport langchain_optional as opt\nmodels._helper\nopt.chat_models._sub_helper\nChatModel._ok\nopt.ChatModel._ok\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(optional_pkg) == {
        "langchain_optional.chat_models._helper": 4,
        "langchain_optional.chat_models._sub_helper": 5,
    }

    try_finally_rebind = tmp_path / "try_finally_rebind.py"
    try_finally_rebind.write_text(
        "import langgraph_sdk as client\ntry:\n    client = client.get_client()\nfinally:\n    pass\nclient._transport\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(try_finally_rebind) == {}

    try_finally_cleanup = tmp_path / "try_finally_cleanup.py"
    try_finally_cleanup.write_text(
        "import langgraph_sdk as client\ndef run():\n    try:\n        return 1\n    finally:\n        client._async\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(try_finally_cleanup) == {"langgraph_sdk._async": 6}

    match_pattern = tmp_path / "match_pattern.py"
    match_pattern.write_text(
        "import langchain_openai.chat_models.base as base\n"
        "import langgraph_sdk as sdk\n"
        "def check(value):\n"
        "    match value:\n"
        "        case base._create_usage_metadata:\n"
        "            return 1\n"
        "        case sdk._async():\n"
        "            return 2\n"
        "def capture(value):\n"
        "    match value:\n"
        "        case sdk if sdk._ok:\n"
        "            return 3\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(match_pattern) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 5,
        "langgraph_sdk._async": 7,
    }

    class_body_read = tmp_path / "class_body_read.py"
    class_body_read.write_text(
        "import langchain_openai.chat_models.base as base\nclass Holder:\n    helper = base._create_usage_metadata\n    base = None\n    ignored = base._not_module\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(class_body_read) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 3,
    }

    conditional_expr = tmp_path / "conditional_expr.py"
    conditional_expr.write_text(
        "import langchain_openai.chat_models.base as base\nimport langgraph_sdk as sdk\nselected = base if enabled else fallback\nselected._create_usage_metadata\nchosen = fallback or sdk\nchosen._async\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(conditional_expr) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 4,
        "langgraph_sdk._async": 6,
    }

    loop_break_else = tmp_path / "loop_break_else.py"
    loop_break_else.write_text(
        "for _ in [1]:\n    import langchain_openai.chat_models.base as base\n    break\nelse:\n    base = object()\nbase._create_usage_metadata\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(loop_break_else) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 6,
    }

    method_before_import = tmp_path / "method_before_import.py"
    method_before_import.write_text(
        "class Late:\n    def run(self):\n        return base._create_usage_metadata\nimport langchain_openai.chat_models.base as base\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(method_before_import) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 3,
    }

    break_through_finally = tmp_path / "break_through_finally.py"
    break_through_finally.write_text(
        "for _ in [1]:\n    try:\n        import langgraph_sdk as client\n        break\n    finally:\n        client = client.get_client()\nclient._transport\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(break_through_finally) == {}

    try_intermediate_except = tmp_path / "try_intermediate_except.py"
    try_intermediate_except.write_text(
        "base = None\ntry:\n    import langchain_openai.chat_models.base as base\n    fail()\n    base = None\nexcept RuntimeError:\n    base._create_usage_metadata\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(try_intermediate_except) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 7,
    }


def test_private_framework_guard_flags_modules_symbols_and_aliases(tmp_path):
    source = tmp_path / "imports.py"
    source.write_text(
        "import langgraph._internal._constants\n"
        "from langgraph.pregel._task_status import read_task_statuses\n"
        "from langchain_openai.chat_models.base import _create_usage_metadata as usage\n"
        "import langgraph_sdk as sdk\n"
        "sdk._async.LangGraphClient\n"
        "from langchain_core import messages as msg\n"
        "msg.utils._convert()\n"
        "from langgraph._internal._constants import *\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(source) == {
        "langgraph._internal._constants": 1,
        "langgraph.pregel._task_status.read_task_statuses": 2,
        "langchain_openai.chat_models.base._create_usage_metadata": 3,
        "langgraph_sdk._async": 5,
        "langchain_core.messages.utils._convert": 7,
        "langgraph._internal._constants.*": 8,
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
        'other.import_module("langgraph._private")\n'
        'base = load("langchain_openai.chat_models.base")\n'
        "symbol = base._create_usage_metadata\n"
        'direct = importlib.import_module("langchain_openai.chat_models.base")._convert_delta_to_message_chunk\n'
        'leaf = __import__("langchain_openai.chat_models.base", fromlist=["ChatOpenAI"])\n'
        "leaf._format_message_content\n"
        'utils_mod = load("langchain_core.messages.utils")\n'
        "utils_mod.logger._log\n"
        "def isolated():\n"
        "    base = object()\n"
        "    return base._not_a_module\n",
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
        "langchain_openai.chat_models.base._create_usage_metadata": 15,
        "langchain_openai.chat_models.base._convert_delta_to_message_chunk": 16,
        "langchain_openai.chat_models.base._format_message_content": 18,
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
