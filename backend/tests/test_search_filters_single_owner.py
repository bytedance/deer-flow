"""Source-pattern ownership gate for shared domain source selection.

The census covers only ``community/*/tools.py``. It proves delegation and the
absence of local copies in those files, not arbitrary helper modules or dynamic
code. Each provider's own tests check the results of filtering.
"""

import ast
from pathlib import Path

import pytest

from deerflow.community.ddg_search import tools as ddg_search_tools

COMMUNITY_ROOT = Path(ddg_search_tools.__file__).resolve().parent.parent
SHARED_OWNER_MODULE = "deerflow.community.search_filters"
SHARED_OWNER_PROVIDERS = {"ddg_search", "serper", "serply", "tencent_wsa", "youcom"}
PUBLIC_HELPERS = {"normalize_domain", "domain_list", "matches_domain_scope"}
REQUIRED_REFERENCES = {"domain_list", "matches_domain_scope"}
REQUIRED_FIELDS = {"include_domains", "exclude_domains"}
FORBIDDEN_LOCAL_NAMES = PUBLIC_HELPERS | {"_normalize_domain", "_domain_list", "_matches_domain_scope", "_decode_ipv4"}
PRIVATE_TO_PUBLIC = {"_normalize_domain": "normalize_domain", "_domain_list": "domain_list", "_matches_domain_scope": "matches_domain_scope"}


def _module_ast(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _owner_aliases(tree: ast.AST) -> tuple[bool, dict[str, str], dict[str, str]]:
    found = False
    functions: dict[str, str] = {}
    modules: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == SHARED_OWNER_MODULE:
                    found = True
                    if alias.asname:
                        modules[alias.asname] = SHARED_OWNER_MODULE
        elif isinstance(node, ast.ImportFrom):
            if node.module == SHARED_OWNER_MODULE:
                found = True
                for alias in node.names:
                    if alias.name in PUBLIC_HELPERS:
                        functions[alias.asname or alias.name] = alias.name
            elif node.module == "deerflow.community":
                for alias in node.names:
                    if alias.name == "search_filters":
                        found = True
                        modules[alias.asname or alias.name] = SHARED_OWNER_MODULE
    return found, functions, modules


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _resolved_helper(node: ast.AST, functions: dict[str, str], modules: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return functions.get(node.id)
    path = _dotted_name(node)
    if path is None:
        return None
    parts = path.split(".")
    if parts[0] in modules:
        parts = [SHARED_OWNER_MODULE, *parts[1:]]
        path = ".".join(parts)
    prefix = SHARED_OWNER_MODULE + "."
    if not path.startswith(prefix):
        return None
    helper = path.removeprefix(prefix)
    return helper if helper in PUBLIC_HELPERS else None


def _referenced_helpers(tree: ast.AST) -> set[str]:
    _, functions, modules = _owner_aliases(tree)
    return {helper for node in ast.walk(tree) if (helper := _resolved_helper(node, functions, modules)) is not None}


def _string_constants(tree: ast.AST) -> set[str]:
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def _canonical_helper(name: str) -> str:
    return PRIVATE_TO_PUBLIC.get(name, name)


def _local_forbidden_bindings(tree: ast.AST) -> set[str]:
    """Find local copies, excluding imports and aliases resolved to the owner."""
    _, functions, modules = _owner_aliases(tree)
    offenders: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in FORBIDDEN_LOCAL_NAMES:
            offenders.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            resolved = _resolved_helper(node.value, functions, modules) if node.value is not None else None
            for target in targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name) and name.id in FORBIDDEN_LOCAL_NAMES and resolved != _canonical_helper(name.id):
                        offenders.add(name.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.asname or alias.name.split(".")[0]) in FORBIDDEN_LOCAL_NAMES:
                    offenders.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                local_name = alias.asname or alias.name
                if local_name not in FORBIDDEN_LOCAL_NAMES:
                    continue
                if node.module == SHARED_OWNER_MODULE and functions.get(local_name) == alias.name:
                    continue
                offenders.add(local_name)
    return offenders


def test_shared_providers_import_and_reference_the_owner() -> None:
    for provider in sorted(SHARED_OWNER_PROVIDERS):
        tree = _module_ast(COMMUNITY_ROOT / provider / "tools.py")
        found, _, _ = _owner_aliases(tree)
        assert found, f"{provider} no longer imports {SHARED_OWNER_MODULE}"
        assert REQUIRED_REFERENCES <= _referenced_helpers(tree), f"{provider} no longer references shared domain helpers"
        assert REQUIRED_FIELDS <= _string_constants(tree), f"{provider} no longer configures both domain lists"


def test_no_provider_tools_grows_a_local_domain_filter_copy() -> None:
    offenders: dict[str, set[str]] = {}
    for path in sorted(COMMUNITY_ROOT.glob("*/tools.py")):
        found = _local_forbidden_bindings(_module_ast(path))
        if found:
            offenders[str(path.relative_to(COMMUNITY_ROOT))] = found
    assert offenders == {}


@pytest.mark.parametrize(
    "source",
    [
        """from deerflow.community.search_filters import domain_list, matches_domain_scope
include = domain_list(extra, "include_domains")
exclude = domain_list(extra, "exclude_domains")
matches_domain_scope(url, include, exclude)
""",
        """from deerflow.community.search_filters import domain_list, matches_domain_scope
include, exclude = (domain_list(extra, name) for name in ("include_domains", "exclude_domains"))
matches_domain_scope(url, include, exclude)
""",
        """from deerflow.community.search_filters import domain_list as parse_domains, matches_domain_scope as in_scope
include = parse_domains(extra, "include_domains")
exclude = parse_domains(extra, "exclude_domains")
in_scope(url, include, exclude)
""",
        """import deerflow.community.search_filters as search_filters
include = search_filters.domain_list(extra, "include_domains")
exclude = search_filters.domain_list(extra, "exclude_domains")
search_filters.matches_domain_scope(url, include, exclude)
""",
        """import deerflow.community.search_filters
include = deerflow.community.search_filters.domain_list(extra, "include_domains")
exclude = deerflow.community.search_filters.domain_list(extra, "exclude_domains")
deerflow.community.search_filters.matches_domain_scope(url, include, exclude)
""",
        """from deerflow.community import search_filters
include = search_filters.domain_list(extra, "include_domains")
exclude = search_filters.domain_list(extra, "exclude_domains")
search_filters.matches_domain_scope(url, include, exclude)
""",
    ],
    ids=["explicit-calls", "generator", "function-alias", "module-alias", "plain-module-import", "from-community"],
)
def test_equivalent_delegation_styles_pass(source: str) -> None:
    tree = ast.parse(source)
    found, _, _ = _owner_aliases(tree)
    assert found
    assert REQUIRED_REFERENCES <= _referenced_helpers(tree)
    assert REQUIRED_FIELDS <= _string_constants(tree)
    assert _local_forbidden_bindings(tree) == set()


@pytest.mark.parametrize("name", sorted(FORBIDDEN_LOCAL_NAMES))
def test_local_public_or_private_helper_definitions_fail(name: str) -> None:
    tree = ast.parse(f"def {name}(value):\n    return value\n")
    assert name in _local_forbidden_bindings(tree)


def test_non_owner_rebinding_fails() -> None:
    tree = ast.parse("from other.filters import domain_list\n")
    assert _local_forbidden_bindings(tree) == {"domain_list"}
