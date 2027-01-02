"""Boundary check: harness layer must not import from app layer.

The deerflow-harness package (packages/harness/deerflow/) is a standalone,
publishable agent framework. It must never depend on the app layer (app/).

This test scans all Python files in the harness package and fails if any
``from app.`` or ``import app.`` statement is found.
"""

import ast
from functools import lru_cache
from pathlib import Path

HARNESS_ROOT = Path(__file__).parent.parent / "packages" / "harness" / "deerflow"
BACKEND_ROOT = Path(__file__).parent.parent
APP_ROOT = BACKEND_ROOT / "app"
COMMUNITY_ROOT = HARNESS_ROOT / "community"
SANDBOX_ROOT = HARNESS_ROOT / "sandbox"
SANDBOX_CATALOG_PATH = SANDBOX_ROOT / "catalog.py"
_BACKEND_ROOT_RESOLVED = BACKEND_ROOT.resolve()
_HARNESS_PKG_ROOT_RESOLVED = (BACKEND_ROOT / "packages" / "harness").resolve()
_COMMUNITY_ROOT_RESOLVED = COMMUNITY_ROOT.resolve()

BANNED_PREFIXES = ("app.",)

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


def _attribute_chain_paths(node: ast.Attribute, aliases: dict[str, set[str]]) -> list[str]:
    attributes: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        attributes.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return []
    roots = sorted(aliases.get(current.id, {current.id}))
    suffix = list(reversed(attributes))
    return [".".join([root, *suffix]) for root in roots]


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
