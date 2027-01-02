"""Static import boundaries for the standalone harness and the backend."""

import ast
import importlib.machinery
import importlib.util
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
    ("app/gateway/hitl_approval.py", "langgraph._internal._constants.NULL_TASK_ID"),
    ("packages/harness/deerflow/models/assistant_payload_replay.py", "langchain_openai.chat_models.base._format_message_content"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils._AsyncHttpxClientWrapper"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils._DEFAULT_CONNECTION_LIMITS"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils._resolve_socket_options"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils._should_bypass_socket_options_for_proxy_env"),
    ("packages/harness/deerflow/models/openai_connections.py", "langchain_openai.chat_models._client_utils.httpx"),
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


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _is_private_segment(name: str) -> bool:
    return name.startswith("_") and not _is_dunder(name)


def _has_private_segment(dotted: str) -> bool:
    parts = dotted.split(".")
    return _is_framework_package(parts[0]) and any(_is_private_segment(part) for part in parts[1:])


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
def _dir_entries(directory: Path) -> frozenset[str]:
    try:
        return frozenset(child.name for child in directory.iterdir())
    except OSError:
        return frozenset()


@lru_cache(maxsize=4096)
def _find_module_source(dotted: str) -> tuple[bool | None, Path | None, bool]:
    """Locate *dotted* on disk using exact filename casing without importing submodules.

    Returns ``(status, source_path, is_package)`` where *status* is ``True`` when
    the top-level package is installed and *dotted* resolves to a module/package,
    ``False`` when the package is installed and *dotted* is not a module/package,
    and ``None`` when the top-level package is not installed in this environment.
    """
    parts = dotted.split(".")
    if not parts or any(not part or part == "__pycache__" for part in parts):
        return False, None, False
    try:
        spec = importlib.util.find_spec(parts[0])
    except (ImportError, ValueError):
        return None, None, False
    if spec is None:
        return None, None, False
    if len(parts) == 1:
        origin = Path(spec.origin) if spec.origin and spec.origin not in ("built-in", "frozen") else None
        is_pkg = bool(spec.submodule_search_locations)
        return True, origin if (origin and origin.suffix == ".py" and origin.is_file()) else None, is_pkg
    search_dirs = [Path(location) for location in (spec.submodule_search_locations or ())]
    if not search_dirs:
        return False, None, False
    ext_suffixes = tuple(importlib.machinery.EXTENSION_SUFFIXES)
    for index, part in enumerate(parts[1:], start=1):
        is_last = index == len(parts) - 1
        next_dirs: list[Path] = []
        leaf_source: Path | None = None
        found_leaf = False
        for directory in search_dirs:
            entries = _dir_entries(directory)
            if part in entries:
                pkg_dir = directory / part
                if pkg_dir.is_dir():
                    pkg_entries = _dir_entries(pkg_dir)
                    if "__init__.py" in pkg_entries or any(name != "__pycache__" and ((pkg_dir / name).is_dir() or name.endswith(".py") or name.endswith(ext_suffixes)) for name in pkg_entries):
                        next_dirs.append(pkg_dir)
            py_name = f"{part}.py"
            if py_name in entries and (directory / py_name).is_file():
                found_leaf = True
                leaf_source = directory / py_name
            elif any(f"{part}{ext}" in entries and (directory / f"{part}{ext}").is_file() for ext in ext_suffixes):
                found_leaf = True
        if is_last:
            if next_dirs:
                init_py = next((d / "__init__.py" for d in next_dirs if "__init__.py" in _dir_entries(d) and (d / "__init__.py").is_file()), None)
                return True, init_py, True
            if found_leaf:
                return True, leaf_source, False
            # A PEP 420 namespace package (no __init__.py) cannot export non-module
            # objects; a missing child there is an uninstalled optional subpackage.
            is_namespace_parent = not any("__init__.py" in _dir_entries(d) and (d / "__init__.py").is_file() for d in search_dirs)
            return (None if is_namespace_parent else False), None, False
        if next_dirs:
            search_dirs = next_dirs
            continue
        if found_leaf:
            return False, None, False
        is_namespace_parent = not any("__init__.py" in _dir_entries(d) and (d / "__init__.py").is_file() for d in search_dirs)
        return (None if is_namespace_parent else False), None, False
    return False, None, False


@lru_cache(maxsize=2048)
def _static_module_reexports(filepath: Path, module_name: str, is_package: bool) -> dict[str, str]:
    try:
        tree = ast.parse(filepath.read_text(encoding="utf-8"), filename=str(filepath))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {}
    exports: dict[str, str] = {}
    non_imports: set[str] = set()
    package_parts = module_name.split(".") if is_package else module_name.split(".")[:-1]

    def resolve_from(node: ast.ImportFrom) -> str | None:
        if node.level == 0:
            return node.module or ""
        ascents = node.level - 1
        if ascents > len(package_parts):
            return None
        base_parts = package_parts[: len(package_parts) - ascents]
        if node.module:
            base_parts.extend(node.module.split("."))
        return ".".join(base_parts)

    def is_type_checking_guard(test: ast.expr) -> bool:
        return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")

    def walk_top(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    root = alias.name.partition(".")[0]
                    exports[alias.asname or root] = alias.name if alias.asname else root
            elif isinstance(stmt, ast.ImportFrom):
                base = resolve_from(stmt)
                if base is None:
                    continue
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    target = f"{base}.{alias.name}" if base else alias.name
                    exports[alias.asname or alias.name] = target
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                non_imports.add(stmt.name)
            elif isinstance(stmt, ast.If):
                if not is_type_checking_guard(stmt.test):
                    walk_top(stmt.body)
                walk_top(stmt.orelse)
            elif isinstance(stmt, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                walk_top(stmt.body)
                for handler in stmt.handlers:
                    walk_top(handler.body)
                walk_top(stmt.orelse)
                walk_top(stmt.finalbody)

    walk_top(list(tree.body))
    for name in non_imports:
        exports.pop(name, None)
    return exports


@lru_cache(maxsize=4096)
def _resolve_module_path(dotted: str) -> tuple[bool | None, str]:
    """Resolve *dotted* to ``(status, canonical_module_path)`` without importing submodules.

    Checks exact-cased module/package paths on disk and follows simple static
    module re-exports inside installed framework packages.
    """
    status, _, _ = _find_module_source(dotted)
    if status is True or status is None:
        return status, dotted
    if not _is_framework_package(dotted.partition(".")[0]) or "." not in dotted:
        return False, dotted

    def resolve_reexport(candidate: str, seen: frozenset[str]) -> str | None:
        if candidate in seen or len(seen) >= 4:
            return None
        cand_status, _, _ = _find_module_source(candidate)
        if cand_status is True:
            return candidate
        if "." not in candidate:
            return None
        parent, attr = candidate.rsplit(".", 1)
        parent_status, parent_src, parent_is_pkg = _find_module_source(parent)
        if parent_status is not True:
            resolved_parent = resolve_reexport(parent, seen | {candidate})
            if resolved_parent is None:
                return None
            direct_child = f"{resolved_parent}.{attr}"
            if _find_module_source(direct_child)[0] is True:
                return direct_child
            parent_status, parent_src, parent_is_pkg = _find_module_source(resolved_parent)
            parent = resolved_parent
        if parent_src is None or not _is_framework_package(parent.partition(".")[0]):
            return None
        target = _static_module_reexports(parent_src, parent, parent_is_pkg).get(attr)
        if not target:
            return None
        return resolve_reexport(target, seen | {candidate})

    resolved = resolve_reexport(dotted, frozenset())
    return (True, resolved) if resolved is not None else (False, dotted)


def _bound_target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for elt in target.elts for name in _bound_target_names(elt)]
    if isinstance(target, ast.Starred):
        return _bound_target_names(target.value)
    return []


def _param_names(args: ast.arguments) -> list[str]:
    names = [arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    if args.vararg:
        names.append(args.vararg.arg)
    if args.kwarg:
        names.append(args.kwarg.arg)
    return names


def _flatten_literal_sequence(elts: list[ast.expr]) -> list[ast.expr] | None:
    expanded: list[ast.expr] = []
    for elt in elts:
        if isinstance(elt, ast.Starred):
            if isinstance(elt.value, (ast.Tuple, ast.List)):
                sub = _flatten_literal_sequence(elt.value.elts)
                if sub is None:
                    return None
                expanded.extend(sub)
            else:
                return None
        else:
            expanded.append(elt)
    return expanded


def _assignment_pairs(target: ast.AST, value: ast.expr) -> list[tuple[str, ast.expr]]:
    if isinstance(target, ast.Name):
        return [(target.id, value)]
    if isinstance(value, ast.NamedExpr):
        return _assignment_pairs(target, value.value)
    if isinstance(value, ast.IfExp):
        return _assignment_pairs(target, value.body) + _assignment_pairs(target, value.orelse)
    if isinstance(value, ast.BoolOp):
        return [pair for branch in value.values for pair in _assignment_pairs(target, branch)]
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
        value_elts = _flatten_literal_sequence(value.elts)
        if value_elts is None:
            return []
        star_indexes = [index for index, elt in enumerate(target.elts) if isinstance(elt, ast.Starred)]
        if not star_indexes:
            if len(target.elts) != len(value_elts):
                return []
            return [pair for t_elt, v_elt in zip(target.elts, value_elts) for pair in _assignment_pairs(t_elt, v_elt)]
        if len(star_indexes) == 1:
            star_idx = star_indexes[0]
            prefix_len = star_idx
            suffix_len = len(target.elts) - star_idx - 1
            if len(value_elts) < prefix_len + suffix_len:
                return []
            pairs = [pair for t_elt, v_elt in zip(target.elts[:prefix_len], value_elts[:prefix_len]) for pair in _assignment_pairs(t_elt, v_elt)]
            if suffix_len:
                pairs.extend(pair for t_elt, v_elt in zip(target.elts[star_idx + 1 :], value_elts[len(value_elts) - suffix_len :]) for pair in _assignment_pairs(t_elt, v_elt))
            return pairs
    return []


def _match_pattern_pairs(pattern: ast.pattern, subject: ast.expr) -> list[tuple[str, ast.expr]]:
    if isinstance(subject, ast.NamedExpr):
        return _match_pattern_pairs(pattern, subject.value)
    if isinstance(subject, ast.IfExp):
        return _match_pattern_pairs(pattern, subject.body) + _match_pattern_pairs(pattern, subject.orelse)
    if isinstance(subject, ast.BoolOp):
        return [pair for branch in subject.values for pair in _match_pattern_pairs(pattern, branch)]
    if isinstance(pattern, ast.MatchAs):
        pairs: list[tuple[str, ast.expr]] = []
        if pattern.name:
            pairs.append((pattern.name, subject))
        if pattern.pattern is not None:
            pairs.extend(_match_pattern_pairs(pattern.pattern, subject))
        return pairs
    if isinstance(pattern, ast.MatchOr):
        return [pair for sub in pattern.patterns for pair in _match_pattern_pairs(sub, subject)]
    if isinstance(pattern, ast.MatchSequence) and isinstance(subject, (ast.Tuple, ast.List)):
        subject_elts = _flatten_literal_sequence(subject.elts)
        if subject_elts is None:
            return []
        star_indexes = [index for index, pat in enumerate(pattern.patterns) if isinstance(pat, ast.MatchStar)]
        if not star_indexes:
            if len(pattern.patterns) != len(subject_elts):
                return []
            return [pair for pat, elt in zip(pattern.patterns, subject_elts) for pair in _match_pattern_pairs(pat, elt)]
        if len(star_indexes) == 1:
            star_idx = star_indexes[0]
            prefix_len = star_idx
            suffix_len = len(pattern.patterns) - star_idx - 1
            if len(subject_elts) < prefix_len + suffix_len:
                return []
            pairs = [pair for pat, elt in zip(pattern.patterns[:prefix_len], subject_elts[:prefix_len]) for pair in _match_pattern_pairs(pat, elt)]
            if suffix_len:
                pairs.extend(pair for pat, elt in zip(pattern.patterns[star_idx + 1 :], subject_elts[len(subject_elts) - suffix_len :]) for pair in _match_pattern_pairs(pat, elt))
            return pairs
    return []


def _literal_iterable_elements(expr: ast.expr) -> list[ast.expr]:
    if isinstance(expr, ast.NamedExpr):
        return _literal_iterable_elements(expr.value)
    if isinstance(expr, ast.IfExp):
        return _literal_iterable_elements(expr.body) + _literal_iterable_elements(expr.orelse)
    if isinstance(expr, ast.BoolOp):
        return [elt for value in expr.values for elt in _literal_iterable_elements(value)]
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        elements: list[ast.expr] = []
        for elt in expr.elts:
            if isinstance(elt, ast.Starred) and isinstance(elt.value, (ast.Tuple, ast.List, ast.Set)):
                elements.extend(elt.value.elts)
            else:
                elements.append(elt)
        return elements
    return []


def _iter_name_refs(iter_expr: ast.expr) -> list[str]:
    if isinstance(iter_expr, ast.NamedExpr):
        return _iter_name_refs(iter_expr.value)
    if isinstance(iter_expr, ast.IfExp):
        return _iter_name_refs(iter_expr.body) + _iter_name_refs(iter_expr.orelse)
    if isinstance(iter_expr, ast.BoolOp):
        return [name for value in iter_expr.values for name in _iter_name_refs(value)]
    if isinstance(iter_expr, ast.Name):
        return [iter_expr.id]
    if isinstance(iter_expr, (ast.Tuple, ast.List, ast.Set)):
        refs: list[str] = []
        for elt in iter_expr.elts:
            if isinstance(elt, ast.Starred):
                refs.extend(_iter_name_refs(elt.value))
        return refs
    return []


def _normalize_reflection_target(value: str) -> str | None:
    if ":" not in value:
        return None
    module_path, attr_name = value.rsplit(":", 1)
    if not module_path or not attr_name or ":" in module_path or module_path.startswith(".") or module_path.endswith(".") or any(ch.isspace() for ch in module_path) or any(ch.isspace() for ch in attr_name):
        return None
    return f"{module_path}.{attr_name}"


def _iter_target_pairs(target: ast.AST, iter_expr: ast.expr) -> list[tuple[str, ast.expr]]:
    return [pair for elt in _literal_iterable_elements(iter_expr) for pair in _assignment_pairs(target, elt)]


def _enclosing_header_exprs(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        exprs: list[ast.AST] = [
            *node.decorator_list,
            *node.args.defaults,
            *(d for d in node.args.kw_defaults if d is not None),
        ]
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg):
            if arg is not None and arg.annotation is not None:
                exprs.append(arg.annotation)
        if node.returns is not None:
            exprs.append(node.returns)
        return exprs
    if isinstance(node, ast.ClassDef):
        return [*node.decorator_list, *node.bases, *node.keywords]
    if isinstance(node, ast.Lambda):
        return [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
    return []


@dataclass
class _ScopeFrame:
    kind: str  # "module", "function", "class"
    names: dict[str, set[str]]
    modules: dict[str, set[str]]
    iterable_modules: dict[str, set[str]]
    globals_: set[str]
    nonlocals_: set[str]


class _PrivateFrameworkScanner(ast.NodeVisitor):
    """Flow-insensitive lexical-scope AST guard for private LangChain/LangGraph imports.

    Design contract (conservative over-approximation):
    - Scopes are isolated lexically (module, function, class, lambda, comprehension),
      honoring ``global`` (direct module lookup), ``nonlocal`` (enclosing functions),
      class LEGB rules, and comprehension walrus bindings in the enclosing scope.
    - Within a single scope, bindings for a name are unioned flow-insensitively:
      control flow (``if``, loops/``break``/``continue``, ``try``/``except*``/``finally``,
      ``match``, short-circuiting) cannot hide a module alias in that scope.
      Reusing a framework module alias for a non-module instance in the same scope
      is intentionally flagged conservatively (use distinct names such as ``sdk`` / ``client``).
    - Installed framework packages are verified on disk with exact filename casing
      and simple static module re-exports without importing submodules (exempting
      non-modules like ``logger``, ``BaseTool``, and ``Generation``); uninstalled
      optional extras and missing subpackages under PEP 420 namespace packages
      fall back to lowercase submodule segments.
    - Also checks symbols accessed through private framework module aliases,
      literal ``getattr``/``hasattr`` lookups on framework modules, literal
      ``module:attribute`` paths passed to ``deerflow.reflection.resolve_variable`` /
      ``resolve_class``, and module alias propagation through conditional/starred
      unpacking, inline and named literal tuple/list/set iterables, and literal
      ``match`` sequence captures.
    - Non-goals: interprocedural dataflow, mutable container/attribute mutation,
      dynamic ``__getattr__`` re-exports, and non-literal dynamic import paths.
    """

    _DYNAMIC_IMPORT_FUNCS = frozenset({"importlib.import_module", "__import__", "builtins.__import__"})
    _GETATTR_FUNCS = frozenset({"getattr", "builtins.getattr"})
    _ATTR_ACCESS_FUNCS = frozenset({"getattr", "builtins.getattr", "hasattr", "builtins.hasattr"})
    _REFLECTION_VARIABLE_FUNCS = frozenset({"deerflow.reflection.resolve_variable", "deerflow.reflection.resolvers.resolve_variable"})
    _REFLECTION_CLASS_FUNCS = frozenset({"deerflow.reflection.resolve_class", "deerflow.reflection.resolvers.resolve_class"})
    _REFLECTION_LOADER_FUNCS = _REFLECTION_VARIABLE_FUNCS | _REFLECTION_CLASS_FUNCS
    _TRACKED_BUILTINS = _DYNAMIC_IMPORT_FUNCS | _ATTR_ACCESS_FUNCS | _REFLECTION_LOADER_FUNCS
    _MAX_UNINSTALLED_MODULE_CANDIDATES = 64

    def __init__(self) -> None:
        self.targets: dict[str, int] = {}
        self._scopes: list[_ScopeFrame] = []

    def _record(self, target: str, lineno: int) -> None:
        parts = target.split(".")
        if _is_framework_package(parts[0]) and any(_is_private_segment(part) for part in parts[1:]):
            existing = self.targets.get(target)
            if existing is None or lineno < existing:
                self.targets[target] = lineno

    def _lookup_nonlocal(self, start_idx: int, name: str, *, table_name: str) -> set[str]:
        result: set[str] = set()
        for outer in reversed(self._scopes[1:start_idx]):
            if outer.kind != "function" or name in outer.globals_:
                continue
            table = getattr(outer, table_name)
            if name in outer.nonlocals_:
                result.update(table.get(name, set()))
                continue
            if name in table:
                return result | table[name]
        return result

    def _lookup(self, name: str, *, table_name: str) -> set[str]:
        result: set[str] = set()
        idx = len(self._scopes) - 1
        while idx >= 0:
            frame = self._scopes[idx]
            table = getattr(frame, table_name)
            if name in frame.globals_:
                mod_table = getattr(self._scopes[0], table_name)
                result.update(table.get(name, set()))
                result.update(mod_table.get(name, set()))
                if table_name == "names" and name not in mod_table:
                    result.add(name)
                return result
            if name in frame.nonlocals_:
                result.update(table.get(name, set()))
                result.update(self._lookup_nonlocal(idx, name, table_name=table_name))
                return result
            if frame.kind == "class":
                result.update(table.get(name, set()))
            elif name in table:
                return result | table[name]
            idx -= 1
            while idx > 0 and self._scopes[idx].kind == "class":
                idx -= 1
        return result if (table_name != "names" or result) else {name}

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
            roots = sorted(self._lookup(current.id, table_name="names"))
        elif isinstance(current, ast.Call):
            name_node = current.args[0] if current.args else next((kw.value for kw in current.keywords if kw.arg == "name"), None)
            has_str_name = isinstance(name_node, ast.Constant) and isinstance(name_node.value, str) and bool(name_node.value)
            has_getattr_args = len(current.args) >= 2
            func_paths = self._resolve_name_paths(current.func) if (has_str_name or has_getattr_args) else []
            roots_set = self._dynamic_import_return_modules(current, func_paths) if has_str_name else set()
            if has_getattr_args and any(path in self._GETATTR_FUNCS for path in func_paths):
                attr_node = current.args[1]
                if isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str) and attr_node.value:
                    roots_set.update(f"{base}.{attr_node.value}" for base in self._resolve_name_paths(current.args[0]))
                if len(current.args) >= 3:
                    roots_set.update(self._resolve_name_paths(current.args[2]))
            roots = sorted(roots_set)
        elif isinstance(current, (ast.IfExp, ast.BoolOp, ast.NamedExpr)):
            roots = self._resolve_name_paths(current)
        else:
            return []
        suffix = list(reversed(attrs))
        return [".".join([root, *suffix]) for root in roots]

    def _dynamic_import_return_modules(self, call: ast.Call, func_paths: list[str] | None = None) -> set[str]:
        name = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "name"), None)
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value):
            return set()
        if func_paths is None:
            func_paths = self._resolve_name_paths(call.func)
        modules: set[str] = set()
        if "importlib.import_module" in func_paths:
            pkg_node = call.args[1] if len(call.args) > 1 else next((kw.value for kw in call.keywords if kw.arg == "package"), None)
            package = pkg_node.value if isinstance(pkg_node, ast.Constant) and isinstance(pkg_node.value, str) else None
            modules.add(_resolve_dynamic_import_target(name.value, package))
        if any(path in ("__import__", "builtins.__import__") for path in func_paths) and not _is_relative_builtin_import(call):
            modules.add(name.value if _has_nonempty_fromlist(call) else name.value.partition(".")[0])
        return modules

    def _resolve_module_candidates(
        self,
        node: ast.expr,
        *,
        edge_deps: dict[tuple[str, str], set[int]] | None = None,
    ) -> dict[str, set[int]]:
        def merge(dst: dict[str, set[int]], src: dict[str, set[int]]) -> None:
            for path, deps in src.items():
                if path in dst:
                    dst[path] |= deps
                else:
                    dst[path] = set(deps)

        if isinstance(node, ast.NamedExpr):
            return self._resolve_module_candidates(node.value, edge_deps=edge_deps)
        if isinstance(node, ast.IfExp):
            out = self._resolve_module_candidates(node.body, edge_deps=edge_deps)
            merge(out, self._resolve_module_candidates(node.orelse, edge_deps=edge_deps))
            return out
        if isinstance(node, ast.BoolOp):
            out: dict[str, set[int]] = {}
            for value in node.values:
                merge(out, self._resolve_module_candidates(value, edge_deps=edge_deps))
            return out
        attrs: list[str] = []
        current: ast.AST = node
        while isinstance(current, ast.Attribute):
            attrs.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            roots = {path: set(edge_deps.get((current.id, path), set())) if edge_deps is not None else set() for path in self._lookup(current.id, table_name="modules")}
        elif isinstance(current, ast.Call):
            name_node = current.args[0] if current.args else next((kw.value for kw in current.keywords if kw.arg == "name"), None)
            has_str_name = isinstance(name_node, ast.Constant) and isinstance(name_node.value, str) and bool(name_node.value)
            has_getattr_args = len(current.args) >= 2
            func_paths = self._resolve_name_paths(current.func) if (has_str_name or has_getattr_args) else []
            roots = {path: set() for path in self._dynamic_import_return_modules(current, func_paths)} if has_str_name else {}
            if has_getattr_args and any(path in self._GETATTR_FUNCS for path in func_paths):
                attr_node = current.args[1]
                if isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str) and attr_node.value:
                    call_id = id(current)
                    for base_path, base_deps in self._resolve_module_candidates(current.args[0], edge_deps=edge_deps).items():
                        if call_id in base_deps:
                            continue
                        candidate = f"{base_path}.{attr_node.value}"
                        status, resolved_path = _resolve_module_path(candidate)
                        if status is True or (status is None and attr_node.value == attr_node.value.lower()):
                            merge(roots, {resolved_path: base_deps | {call_id}})
                if len(current.args) >= 3:
                    merge(roots, self._resolve_module_candidates(current.args[2], edge_deps=edge_deps))
        elif isinstance(current, (ast.IfExp, ast.BoolOp, ast.NamedExpr)):
            roots = self._resolve_module_candidates(current, edge_deps=edge_deps)
        else:
            return {}
        if not attrs:
            return roots
        attr_id = id(node)
        suffix = list(reversed(attrs))
        resolved: dict[str, set[int]] = {}
        for root, deps in roots.items():
            if attr_id in deps:
                continue
            candidate = ".".join([root, *suffix])
            status, resolved_path = _resolve_module_path(candidate)
            if status is True or (status is None and all(part == part.lower() for part in suffix)):
                merge(resolved, {resolved_path: deps | {attr_id}})
        return resolved

    def _resolve_module_expr(self, node: ast.expr) -> set[str]:
        return set(self._resolve_module_candidates(node))

    def _collect_scope(
        self,
        kind: str,
        nodes: list[ast.AST],
        *,
        initial_locals: list[str] | None = None,
    ) -> tuple[_ScopeFrame, list[tuple[str, ast.expr]], list[tuple[str, ast.expr]], list[tuple[str, str]], list[tuple[str, ast.expr, tuple[tuple[ast.comprehension, ...], ...]]]]:
        names: dict[str, set[str]] = {}
        modules: dict[str, set[str]] = {}
        iterable_modules: dict[str, set[str]] = {}
        globals_: set[str] = set()
        nonlocals_: set[str] = set()
        assignments: list[tuple[str, ast.expr]] = []
        iterable_bindings: list[tuple[str, ast.expr]] = []
        iter_name_bindings: list[tuple[str, str]] = []
        comp_walruses: list[tuple[str, ast.expr, tuple[tuple[ast.comprehension, ...], ...]]] = []

        def mark_local(name: str) -> None:
            names.setdefault(name, set())
            modules.setdefault(name, set())
            iterable_modules.setdefault(name, set())

        for local in initial_locals or ():
            mark_local(local)

        def collect_comp_walrus(node: ast.AST, layers: tuple[tuple[ast.comprehension, ...], ...]) -> None:
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                if node.generators:
                    collect_comp_walrus(node.generators[0].iter, layers)
                inner_layers = (*layers, tuple(node.generators))
                for idx, gen in enumerate(node.generators):
                    if idx > 0:
                        collect_comp_walrus(gen.iter, inner_layers)
                    for if_expr in gen.ifs:
                        collect_comp_walrus(if_expr, inner_layers)
                if isinstance(node, ast.DictComp):
                    collect_comp_walrus(node.key, inner_layers)
                    collect_comp_walrus(node.value, inner_layers)
                else:
                    collect_comp_walrus(node.elt, inner_layers)
                return
            if isinstance(node, ast.Lambda):
                for expr in _enclosing_header_exprs(node):
                    collect_comp_walrus(expr, layers)
                return
            if isinstance(node, ast.NamedExpr):
                mark_local(node.target.id)
                comp_walruses.append((node.target.id, node.value, layers))
            for child in ast.iter_child_nodes(node):
                collect_comp_walrus(child, layers)

        def walk_shallow(node: ast.AST) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                mark_local(node.name)
                for expr in _enclosing_header_exprs(node):
                    walk_shallow(expr)
                return
            if isinstance(node, ast.Lambda):
                for expr in _enclosing_header_exprs(node):
                    walk_shallow(expr)
                return
            if isinstance(node, getattr(ast, "TypeAlias", ())):
                mark_local(node.name.id)
                return
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                # Walrus targets inside comprehensions bind in the enclosing scope
                # while their RHS resolves under the comprehension's own bindings.
                collect_comp_walrus(node, ())
                return
            if isinstance(node, ast.Global):
                globals_.update(node.names)
                return
            if isinstance(node, ast.Nonlocal):
                nonlocals_.update(node.names)
                return
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self._record(alias.name, alias.lineno)
                    root = alias.name.partition(".")[0]
                    bound = alias.asname or root
                    target = alias.name if alias.asname else root
                    names.setdefault(bound, set()).add(target)
                    modules.setdefault(bound, set()).add(target)
                return
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    for alias in node.names:
                        if alias.name != "*":
                            mark_local(alias.asname or alias.name)
                    return
                parent_installed = _resolve_module_path(node.module)[0] is True if node.module else True
                for alias in node.names:
                    target = f"{node.module}.{alias.name}"
                    self._record(target, alias.lineno)
                    if alias.name == "*":
                        continue
                    bound = alias.asname or alias.name
                    names.setdefault(bound, set()).add(target)
                    status, resolved_path = _resolve_module_path(target)
                    if not parent_installed and status is False:
                        status = None
                    if status is True or (status is None and alias.name == alias.name.lower()):
                        modules.setdefault(bound, set()).add(resolved_path)
                    else:
                        modules.setdefault(bound, set())
                return
            if isinstance(node, ast.Assign):
                elts = _literal_iterable_elements(node.value)
                for target in node.targets:
                    for name in _bound_target_names(target):
                        mark_local(name)
                    assignments.extend(_assignment_pairs(target, node.value))
                    if isinstance(target, ast.Name) and elts:
                        iterable_bindings.extend((target.id, elt) for elt in elts)
            elif isinstance(node, ast.AnnAssign):
                for name in _bound_target_names(node.target):
                    mark_local(name)
                if node.value is not None:
                    assignments.extend(_assignment_pairs(node.target, node.value))
                    if isinstance(node.target, ast.Name):
                        iterable_bindings.extend((node.target.id, elt) for elt in _literal_iterable_elements(node.value))
            elif isinstance(node, ast.NamedExpr):
                mark_local(node.target.id)
                assignments.append((node.target.id, node.value))
                iterable_bindings.extend((node.target.id, elt) for elt in _literal_iterable_elements(node.value))
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                for name in _bound_target_names(node.target):
                    mark_local(name)
                assignments.extend(_iter_target_pairs(node.target, node.iter))
                if isinstance(node.target, ast.Name):
                    iter_name_bindings.extend((node.target.id, iter_name) for iter_name in _iter_name_refs(node.iter))
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        for name in _bound_target_names(item.optional_vars):
                            mark_local(name)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                mark_local(node.name)
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    assignments.extend(_match_pattern_pairs(case.pattern, node.subject))
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                mark_local(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                mark_local(node.rest)

            for child in ast.iter_child_nodes(node):
                walk_shallow(child)

        for stmt in nodes:
            walk_shallow(stmt)

        return (
            _ScopeFrame(kind=kind, names=names, modules=modules, iterable_modules=iterable_modules, globals_=globals_, nonlocals_=nonlocals_),
            assignments,
            iterable_bindings,
            iter_name_bindings,
            comp_walruses,
        )

    def _build_comprehension_frame(
        self,
        generators: tuple[ast.comprehension, ...] | list[ast.comprehension],
        *,
        edge_deps: dict[tuple[str, str], set[int]] | None = None,
    ) -> tuple[_ScopeFrame, dict[tuple[str, str], set[int]] | None]:
        comp_locals = [name for gen in generators for name in _bound_target_names(gen.target)]
        names: dict[str, set[str]] = {local: set() for local in comp_locals}
        modules: dict[str, set[str]] = {local: set() for local in comp_locals}
        iterable_modules: dict[str, set[str]] = {local: set() for local in comp_locals}
        layer_deps = {k: set(v) for k, v in edge_deps.items() if k[0] not in names} if edge_deps is not None else None

        def bind_generator(gen: ast.comprehension, deps_map: dict[tuple[str, str], set[int]] | None) -> None:
            for target_name, value in _iter_target_pairs(gen.target, gen.iter):
                resolved_mods = self._resolve_module_candidates(value, edge_deps=deps_map)
                if resolved_mods:
                    mod_set = modules.setdefault(target_name, set())
                    name_set = names.setdefault(target_name, set())
                    for path, deps in resolved_mods.items():
                        if path not in mod_set:
                            if len(mod_set) >= self._MAX_UNINSTALLED_MODULE_CANDIDATES and _resolve_module_path(path)[0] is None:
                                continue
                            mod_set.add(path)
                            name_set.add(path)
                            if layer_deps is not None:
                                layer_deps[(target_name, path)] = set(deps)
                func_paths = {p for p in self._resolve_name_paths(value) if p in self._TRACKED_BUILTINS}
                if func_paths:
                    names.setdefault(target_name, set()).update(func_paths)
            if isinstance(gen.target, ast.Name):
                for iter_name in _iter_name_refs(gen.iter):
                    iter_mods = self._lookup(iter_name, table_name="iterable_modules")
                    if iter_mods:
                        modules.setdefault(gen.target.id, set()).update(iter_mods)
                        names.setdefault(gen.target.id, set()).update(iter_mods)

        if generators:
            bind_generator(generators[0], edge_deps)
        frame = _ScopeFrame(kind="function", names=names, modules=modules, iterable_modules=iterable_modules, globals_=set(), nonlocals_=set())
        if len(generators) > 1:
            self._scopes.append(frame)
            try:
                for gen in generators[1:]:
                    bind_generator(gen, layer_deps)
            finally:
                self._scopes.pop()
        return frame, layer_deps

    def _visit_scope(
        self,
        kind: str,
        nodes: list[ast.AST],
        *,
        initial_locals: list[str] | None = None,
    ) -> None:
        frame, assignments, iterable_bindings, iter_name_bindings, comp_walruses = self._collect_scope(kind, nodes, initial_locals=initial_locals)
        edge_deps: dict[tuple[str, str], set[int]] = {}
        self._scopes.append(frame)

        def apply_binding(target_name: str, value: ast.expr, deps_map: dict[tuple[str, str], set[int]] | None) -> bool:
            updated = False
            resolved_mods = self._resolve_module_candidates(value, edge_deps=deps_map)
            if resolved_mods:
                mod_set = frame.modules.setdefault(target_name, set())
                name_set = frame.names.setdefault(target_name, set())
                for path, deps in resolved_mods.items():
                    key = (target_name, path)
                    if path not in mod_set:
                        if len(mod_set) >= self._MAX_UNINSTALLED_MODULE_CANDIDATES and _resolve_module_path(path)[0] is None:
                            continue
                        mod_set.add(path)
                        name_set.add(path)
                        edge_deps[key] = set(deps)
                        updated = True
                    elif not deps and edge_deps.get(key):
                        edge_deps[key] = set()
                        updated = True
            func_paths = {p for p in self._resolve_name_paths(value) if p in self._TRACKED_BUILTINS}
            if func_paths:
                name_set = frame.names.setdefault(target_name, set())
                if not func_paths.issubset(name_set):
                    name_set.update(func_paths)
                    updated = True
            return updated

        try:
            changed = True
            while changed and (assignments or iterable_bindings or iter_name_bindings or comp_walruses):
                changed = False
                for target_name, value in assignments:
                    if apply_binding(target_name, value, edge_deps):
                        changed = True
                for target_name, elt in iterable_bindings:
                    resolved_mods = self._resolve_module_candidates(elt, edge_deps=edge_deps)
                    if resolved_mods:
                        iter_set = frame.iterable_modules.setdefault(target_name, set())
                        for path in resolved_mods:
                            if path not in iter_set:
                                if len(iter_set) >= self._MAX_UNINSTALLED_MODULE_CANDIDATES and _resolve_module_path(path)[0] is None:
                                    continue
                                iter_set.add(path)
                                changed = True
                for target_name, iter_name in iter_name_bindings:
                    iter_mods = self._lookup(iter_name, table_name="iterable_modules")
                    if iter_mods:
                        mod_set = frame.modules.setdefault(target_name, set())
                        name_set = frame.names.setdefault(target_name, set())
                        if not iter_mods.issubset(mod_set):
                            mod_set.update(iter_mods)
                            name_set.update(iter_mods)
                            changed = True
                for target_name, value, layers in comp_walruses:
                    pushed = 0
                    cur_deps: dict[tuple[str, str], set[int]] | None = edge_deps
                    try:
                        for gens in layers:
                            comp_frame, cur_deps = self._build_comprehension_frame(gens, edge_deps=cur_deps)
                            self._scopes.append(comp_frame)
                            pushed += 1
                        if apply_binding(target_name, value, cur_deps):
                            changed = True
                    finally:
                        for _ in range(pushed):
                            self._scopes.pop()
            for node in nodes:
                self.visit(node)
        finally:
            self._scopes.pop()

    def visit_Module(self, node: ast.Module) -> None:
        self._visit_scope("module", list(node.body))

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for type_param in getattr(node, "type_params", ()):
            self.visit(type_param)
        for expr in _enclosing_header_exprs(node):
            self.visit(expr)
        self._visit_scope("function", list(node.body), initial_locals=_param_names(node.args))

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for type_param in getattr(node, "type_params", ()):
            self.visit(type_param)
        for expr in _enclosing_header_exprs(node):
            self.visit(expr)
        self._visit_scope("class", list(node.body))

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for expr in _enclosing_header_exprs(node):
            self.visit(expr)
        self._visit_scope("function", [node.body], initial_locals=_param_names(node.args))

    def _visit_comprehension(self, generators: list[ast.comprehension], elements: list[ast.AST]) -> None:
        if generators:
            self.visit(generators[0].iter)
        frame, _ = self._build_comprehension_frame(generators)
        body: list[ast.AST] = []
        for idx, gen in enumerate(generators):
            if idx > 0:
                body.append(gen.iter)
            body.extend(gen.ifs)
        body.extend(elements)
        self._scopes.append(frame)
        try:
            for node in body:
                self.visit(node)
        finally:
            self._scopes.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, [node.key, node.value])

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if not _is_dunder(node.attr):
            attr_is_private = _is_private_segment(node.attr)
            for module_path in sorted(self._resolve_module_expr(node.value)):
                if attr_is_private or _has_private_segment(module_path):
                    self._record(f"{module_path}.{node.attr}", node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func_paths = self._resolve_name_paths(node.func)
        name = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "name"), None)
        if isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value:
            if "importlib.import_module" in func_paths:
                pkg_node = node.args[1] if len(node.args) > 1 else next((kw.value for kw in node.keywords if kw.arg == "package"), None)
                package = pkg_node.value if isinstance(pkg_node, ast.Constant) and isinstance(pkg_node.value, str) else None
                self._record(_resolve_dynamic_import_target(name.value, package), node.lineno)
            if any(path in ("__import__", "builtins.__import__") for path in func_paths) and not _is_relative_builtin_import(node):
                self._record(name.value, node.lineno)
                for entry in _literal_fromlist_entries(node):
                    self._record(f"{name.value}.{entry}", node.lineno)
        if any(path in self._ATTR_ACCESS_FUNCS for path in func_paths) and len(node.args) >= 2:
            attr_node = node.args[1]
            if isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str) and attr_node.value and not _is_dunder(attr_node.value):
                attr_is_private = _is_private_segment(attr_node.value)
                for module_path in sorted(self._resolve_module_expr(node.args[0])):
                    if attr_is_private or _has_private_segment(module_path):
                        self._record(f"{module_path}.{attr_node.value}", node.lineno)
        for loader_funcs, kw_name in (
            (self._REFLECTION_VARIABLE_FUNCS, "variable_path"),
            (self._REFLECTION_CLASS_FUNCS, "class_path"),
        ):
            if any(path in loader_funcs for path in func_paths):
                path_node = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == kw_name), None)
                if isinstance(path_node, ast.Constant) and isinstance(path_node.value, str):
                    target = _normalize_reflection_target(path_node.value)
                    if target is not None:
                        self._record(target, node.lineno)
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
        "from langchain_core.outputs import Generation\n"
        "from langchain_core.messages.ai import logging as ai_logging\n"
        "from .langgraph_adapter import _helper\n"
        "client = sdk.get_client()\n"
        "client._transport, sdk.__version__, BaseTool._to_args_and_kwargs.__code__, tools.BaseTool._to_args_and_kwargs, langgrapher._helper\n"
        "logger._log, utils.logger._log, Generation._iter, ai_logging._srcfile\n"
        "getattr(client, '_client', None)\n"
        "getattr(BaseTool, '_to_args_and_kwargs', None)\n"
        "getattr(logger, '_log', None)\n"
        "getattr(Generation, '_iter', None)\n"
        "getattr(sdk, '__version__', None)\n"
        "hasattr(client, '_client')\n"
        "def shadowed_builtins():\n"
        "    getattr = lambda obj, name, default=None: default\n"
        "    hasattr = lambda obj, name: False\n"
        "    return getattr(sdk, '_async', None), hasattr(sdk, '_async')\n"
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

    optional_subpkg = tmp_path / "optional_subpkg.py"
    optional_subpkg.write_text(
        "from langgraph.checkpoint.postgres import base as pg\nfrom langgraph.checkpoint.postgres import PostgresSaver\nhelper = pg._keep_latest\nPostgresSaver._ok\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(optional_subpkg) == {
        "langgraph.checkpoint.postgres.base._keep_latest": 3,
    }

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
        "            return 3\n"
        "def literal_capture():\n"
        "    match (True, base):\n"
        "        case (True, cap) if cap._convert_delta_to_message_chunk:\n"
        "            return cap._format_message_content\n"
        "    match (base, 'x', sdk):\n"
        "        case (head_mod, *_, tail_mod):\n"
        "            return head_mod._from_match_star, tail_mod._async\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(match_pattern) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 5,
        "langgraph_sdk._async": 7,
        "langchain_openai.chat_models.base._convert_delta_to_message_chunk": 15,
        "langchain_openai.chat_models.base._format_message_content": 16,
        "langchain_openai.chat_models.base._from_match_star": 19,
    }

    class_and_late = tmp_path / "class_and_late.py"
    class_and_late.write_text(
        "class Late:\n    helper = base._create_usage_metadata\n    base = None\n    def run(self):\n        return base._convert_delta_to_message_chunk\nimport langchain_openai.chat_models.base as base\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(class_and_late) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 2,
        "langchain_openai.chat_models.base._convert_delta_to_message_chunk": 5,
    }

    control_flow_union = tmp_path / "control_flow_union.py"
    control_flow_union.write_text(
        "from importlib import import_module\n"
        "def check(cond, enabled, fallback):\n"
        "    for _ in [1]:\n"
        "        if cond:\n"
        "            import langchain_openai.chat_models.base as loop_mod\n"
        "            continue\n"
        "        loop_mod = None\n"
        "    loop_mod._create_usage_metadata\n"
        "    try:\n"
        "        raise ExceptionGroup('g', [ValueError(), TypeError()])\n"
        "    except* ValueError:\n"
        "        import langgraph_sdk as grp\n"
        "    except* TypeError:\n"
        "        grp._async\n"
        "    selected = loop_mod if enabled else fallback\n"
        "    enabled and (selected := object())\n"
        "    selected._format_message_content\n"
        "    [walrus_mod := import_module('langchain_openai.chat_models.base') for _ in [1]]\n"
        "    walrus_mod._convert_delta_to_message_chunk\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(control_flow_union) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 8,
        "langgraph_sdk._async": 14,
        "langchain_openai.chat_models.base._format_message_content": 17,
        "langchain_openai.chat_models.base._convert_delta_to_message_chunk": 19,
    }

    comp_shadow = tmp_path / "comp_shadow.py"
    comp_shadow.write_text(
        "import langgraph_sdk as outer\n"
        "def isolated(clients):\n"
        "    [outer := object() for _ in [1]]\n"
        "    [(client := outer) for outer in clients]\n"
        "    return outer._transport, client._transport\n"
        "def comp_walrus_shadow(clients):\n"
        "    import langgraph_sdk as sdk\n"
        "    [(client := sdk) for sdk in clients]\n"
        "    return client._transport\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(comp_shadow) == {}

    iter_targets = tmp_path / "iter_targets.py"
    iter_targets.write_text(
        "import langchain_openai.chat_models.base as oa\n"
        "import langchain_anthropic.chat_models as ant\n"
        "m = object()\n"
        "helpers = [m._create_usage_metadata for m in (oa, ant)]\n"
        "m._still_instance\n"
        "for name, mod in [('oa', oa), ('ant', ant)]:\n"
        "    mod._convert_delta_to_message_chunk\n"
        "chosen = [picked := item for item in (oa,)]\n"
        "picked._format_message_content\n"
        "primary, secondary = (oa, ant) if m else (ant, oa)\n"
        "primary._from_cond_unpack\n"
        "for sdk, *_ in [(oa, 'openai', 'chat')]:\n"
        "    sdk._from_star_prefix\n"
        "starred = [tail._from_star_suffix for *_, tail in [('a', 'b', ant)]]\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(iter_targets) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 4,
        "langchain_anthropic.chat_models._create_usage_metadata": 4,
        "langchain_openai.chat_models.base._convert_delta_to_message_chunk": 7,
        "langchain_anthropic.chat_models._convert_delta_to_message_chunk": 7,
        "langchain_openai.chat_models.base._format_message_content": 9,
        "langchain_openai.chat_models.base._from_cond_unpack": 11,
        "langchain_anthropic.chat_models._from_cond_unpack": 11,
        "langchain_openai.chat_models.base._from_star_prefix": 13,
        "langchain_anthropic.chat_models._from_star_suffix": 14,
    }

    cyclic_optional = tmp_path / "cyclic_optional.py"
    cyclic_optional.write_text(
        "import langchain_optional as models\n"
        "models = models.chat_models\n"
        "models.ChatModel\n"
        "import langchain_optional as a\n"
        "b = a.chat_models\n"
        "a = b.base\n"
        "a._helper\n"
        "import langchain_optional as fan\n" + "".join(f"fan = fan.s{i}\n" for i in range(16)) + "fan.PublicClass\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(cyclic_optional) == {
        "langchain_optional._helper": 7,
        "langchain_optional.chat_models.base._helper": 7,
    }

    declared_union = tmp_path / "declared_union.py"
    declared_union.write_text(
        "import langchain_openai.chat_models.base as pkg\n"
        "def cond_global(enabled):\n"
        "    global pkg\n"
        "    if enabled:\n"
        "        import os as pkg\n"
        "    return pkg._create_usage_metadata\n"
        "def outer_nonlocal(enabled):\n"
        "    import langchain_openai.chat_models.base as nl\n"
        "    def mid():\n"
        "        nonlocal nl\n"
        "        if enabled:\n"
        "            import os as nl\n"
        "        def leaf():\n"
        "            nonlocal nl\n"
        "            return nl._convert_delta_to_message_chunk\n"
        "        return leaf\n"
        "class ClassFallback:\n"
        "    helper = pkg._format_message_content\n"
        "    import os as pkg\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(declared_union) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 6,
        "langchain_openai.chat_models.base._convert_delta_to_message_chunk": 15,
        "langchain_openai.chat_models.base._format_message_content": 18,
    }

    header_walrus = tmp_path / "header_walrus.py"
    header_walrus.write_text(
        "import langchain_openai.chat_models.base as base\n"
        "def f(x=(d_alias := base), *, y=(kw_alias := base)):\n"
        "    pass\n"
        "def g(x: (ann_alias := base)) -> (ret_alias := base):\n"
        "    pass\n"
        "@dec(dec_alias := base)\n"
        "def h():\n"
        "    pass\n"
        "lam = lambda x=(lam_alias := base): x\n"
        "class Sub((cls_alias := base).Base, metaclass=(meta_alias := base)):\n"
        "    pass\n"
        "[(lambda y=(comp_lam := base): y) for _ in [1]]\n"
        "d_alias._d\n"
        "kw_alias._kw\n"
        "ann_alias._ann\n"
        "ret_alias._ret\n"
        "dec_alias._dec\n"
        "lam_alias._lam\n"
        "cls_alias._cls\n"
        "meta_alias._meta\n"
        "comp_lam._comp\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(header_walrus) == {
        "langchain_openai.chat_models.base._d": 13,
        "langchain_openai.chat_models.base._kw": 14,
        "langchain_openai.chat_models.base._ann": 15,
        "langchain_openai.chat_models.base._ret": 16,
        "langchain_openai.chat_models.base._dec": 17,
        "langchain_openai.chat_models.base._lam": 18,
        "langchain_openai.chat_models.base._cls": 19,
        "langchain_openai.chat_models.base._meta": 20,
        "langchain_openai.chat_models.base._comp": 21,
    }

    named_iterables = tmp_path / "named_iterables.py"
    named_iterables.write_text(
        "import langchain_openai.chat_models.base as oa\n"
        "import langchain_anthropic.chat_models as ant\n"
        "providers = (oa, ant)\n"
        "helpers = [m._create_usage_metadata for m in providers]\n"
        "for m in providers:\n"
        "    m._from_loop\n"
        "def shadowed_element():\n"
        "    oa = object()\n"
        "    return [m._from_outer_tuple for m in providers]\n"
        "def shadowed_tuple():\n"
        "    providers = (object(),)\n"
        "    return [m._not_a_framework_module for m in providers]\n"
        "plain = (1, 'x')\n"
        "ignored = [v._not_a_module for v in plain]\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(named_iterables) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 4,
        "langchain_anthropic.chat_models._create_usage_metadata": 4,
        "langchain_openai.chat_models.base._from_loop": 6,
        "langchain_anthropic.chat_models._from_loop": 6,
        "langchain_openai.chat_models.base._from_outer_tuple": 9,
        "langchain_anthropic.chat_models._from_outer_tuple": 9,
    }

    reflection_calls = tmp_path / "reflection_calls.py"
    reflection_calls.write_text(
        "import deerflow.reflection as refl\n"
        "from deerflow.reflection import resolve_class, resolve_variable\n"
        "from deerflow.reflection.resolvers import resolve_variable as resolve_var\n"
        'usage = resolve_variable("langchain_openai.chat_models.base:_create_usage_metadata")\n'
        'client = resolve_class("langgraph_sdk._async:LangGraphClient")\n'
        'kw_var = resolve_var(variable_path="langgraph._internal._constants:CONFIG_KEY")\n'
        'kw_cls = refl.resolve_class(class_path="langgraph.pregel._task_status:Status")\n'
        "alias = resolve_variable\n"
        'aliased = alias("langchain_anthropic._private:Helper")\n'
        'public_cls = resolve_class("langchain_openai:ChatOpenAI")\n'
        'dunder = resolve_variable("langgraph_sdk:__version__")\n'
        "dynamic = resolve_variable(configured_path)\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(reflection_calls) == {
        "langchain_openai.chat_models.base._create_usage_metadata": 4,
        "langgraph_sdk._async.LangGraphClient": 5,
        "langgraph._internal._constants.CONFIG_KEY": 6,
        "langgraph.pregel._task_status.Status": 7,
        "langchain_anthropic._private.Helper": 9,
    }

    chained_calls_source = "result = text" + '.replace("x", "y")' * 17 + "\n"
    tree = ast.parse(chained_calls_source)
    scanner = _PrivateFrameworkScanner()
    resolve_calls = 0
    original_resolve = scanner._resolve_name_paths

    def counting_resolve(node: ast.expr) -> list[str]:
        nonlocal resolve_calls
        resolve_calls += 1
        return original_resolve(node)

    scanner._resolve_name_paths = counting_resolve  # type: ignore[method-assign]
    scanner.visit(tree)
    assert scanner.targets == {}
    assert resolve_calls < 1000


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
        "from langchain_core.messages.ai import types\n"
        "types._get_data_content_block_types\n"
        "import langchain_core.messages.ai as ai_mod\n"
        "ai_mod.types._helper\n"
        "from langchain_core.outputs import generation\n"
        "generation._lower_case_mod\n"
        "from langgraph._internal._constants import *\n",
        encoding="utf-8",
    )
    assert _private_framework_imports(source) == {
        "langgraph._internal._constants": 1,
        "langgraph.pregel._task_status.read_task_statuses": 2,
        "langchain_openai.chat_models.base._create_usage_metadata": 3,
        "langgraph_sdk._async": 5,
        "langgraph_sdk._async.LangGraphClient": 5,
        "langchain_core.messages.utils._convert": 7,
        "langchain_core.messages.content._get_data_content_block_types": 9,
        "langchain_core.messages.content._helper": 11,
        "langchain_core.outputs.generation._lower_case_mod": 13,
        "langgraph._internal._constants.*": 14,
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
        "from langchain_core import messages as msg_pkg\n"
        "ga = getattr\n"
        'ga(base, "_getattr_alias", None)\n'
        'hasattr(base, "_hasattr_check")\n'
        'getattr(msg_pkg, "utils")._via_getattr_mod\n'
        'fallback_mod = getattr(base, "missing", base)\n'
        "fallback_mod._via_getattr_default\n"
        'getattr(base, "missing", base)._via_getattr_default_chain\n'
        '__import__("importlib").import_module("langgraph._via_chained_importlib")\n'
        '__import__("importlib").import_module("langchain_openai.chat_models.base")._via_chained_return\n'
        'getattr(__import__("importlib"), "import_module")("langgraph._via_getattr_importlib")\n'
        'getattr(other, "missing", load)("langgraph._via_getattr_default_loader")\n'
        "def dual_loader(legacy):\n"
        "    if legacy:\n"
        "        loader = __import__\n"
        '        return loader("langgraph", fromlist=["_from_dual_loader"])\n'
        "    loader = load\n"
        '    return loader("langchain_openai.chat_models.base")._from_dual_return\n'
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
        "langchain_openai.chat_models.base._getattr_alias": 23,
        "langchain_openai.chat_models.base._hasattr_check": 24,
        "langchain_core.messages.utils._via_getattr_mod": 25,
        "langchain_openai.chat_models.base._via_getattr_default": 27,
        "langchain_openai.chat_models.base._via_getattr_default_chain": 28,
        "langgraph._via_chained_importlib": 29,
        "langchain_openai.chat_models.base._via_chained_return": 30,
        "langgraph._via_getattr_importlib": 31,
        "langgraph._via_getattr_default_loader": 32,
        "langgraph._from_dual_loader": 36,
        "langchain_openai._from_dual_return": 38,
        "langchain_openai.chat_models.base._from_dual_return": 38,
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

    # Allowing a private module alias still flags newly accessed symbols (public or private)
    # via attribute access, getattr/hasattr, or direct import, while keeping class/instance
    # attributes and dunders exempt.
    client_utils = tmp_path / "openai_connections.py"
    client_utils.write_text(
        "from langchain_openai.chat_models import _client_utils as _langchain_clients\n"
        'getattr(_langchain_clients, "_get_default_httpx_client", None)\n'
        "_langchain_clients.StreamChunkTimeoutError\n"
        'getattr(_langchain_clients, "StreamChunkTimeoutError")\n'
        'hasattr(_langchain_clients, "StreamChunkTimeoutError")\n'
        "from langchain_openai.chat_models._client_utils import StreamChunkTimeoutError\n"
        "err = StreamChunkTimeoutError('timeout')\n"
        "err.args, StreamChunkTimeoutError.__name__, _langchain_clients.__name__\n",
        encoding="utf-8",
    )
    module_only_allowlist = {("openai_connections.py", "langchain_openai.chat_models._client_utils")}
    getattr_violations = _private_framework_violations([client_utils], module_only_allowlist)
    assert len(getattr_violations) == 2
    assert any("openai_connections.py:2" in issue and "langchain_openai.chat_models._client_utils._get_default_httpx_client" in issue for issue in getattr_violations)
    assert any("openai_connections.py:3" in issue and "langchain_openai.chat_models._client_utils.StreamChunkTimeoutError" in issue for issue in getattr_violations)

    for snippet, expected_line in (
        ("from langchain_openai.chat_models import _client_utils as _langchain_clients\n_langchain_clients.StreamChunkTimeoutError\n", 2),
        ('from langchain_openai.chat_models import _client_utils as _langchain_clients\ngetattr(_langchain_clients, "StreamChunkTimeoutError")\n', 2),
        ("from langchain_openai.chat_models._client_utils import StreamChunkTimeoutError\n", 1),
    ):
        probe = tmp_path / "probe.py"
        probe.write_text(snippet, encoding="utf-8")
        assert _private_framework_imports(probe)["langchain_openai.chat_models._client_utils.StreamChunkTimeoutError"] == expected_line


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
