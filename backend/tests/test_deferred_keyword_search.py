"""Opt-in literal intent search for deferred tools."""

import pytest
from langchain_core.tools import StructuredTool

from deerflow.tools.builtins.tool_search import (
    MAX_KEYWORD_QUERY_CHARS,
    MAX_KEYWORD_QUERY_TERMS,
    MAX_RESULTS,
    DeferredToolCatalog,
    build_tool_search_tool,
)


def make_tool(name, description="A deferred tool."):
    return StructuredTool.from_function(lambda query="": query, name=name, description=description)


def _rank_catalog_keywords_before(query: str, tools: tuple[StructuredTool, ...]) -> list[StructuredTool]:
    """Previous double-scan implementation, kept as an ordering reference."""
    terms = tuple(dict.fromkeys(query[:MAX_KEYWORD_QUERY_CHARS].casefold().split()))[:MAX_KEYWORD_QUERY_TERMS]
    if not terms:
        return []
    scored: list[tuple[tuple[int, int], StructuredTool]] = []
    for candidate in tools:
        name = candidate.name.casefold()
        description = (candidate.description or "").casefold()
        name_hits = sum(term in name for term in terms)
        coverage = sum(term in name or term in description for term in terms)
        if coverage:
            scored.append(((coverage, name_hits), candidate))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [candidate for _, candidate in scored[:MAX_RESULTS]]


def _synthetic_tools(count: int) -> tuple[StructuredTool, ...]:
    words = ("notebook", "jupyter", "search", "export", "translate", "record", "draft", "sum")
    return tuple(
        make_tool(
            f"mcp_{i:04d}_{words[i % 4]}" if i % 3 else f"mcp_{i:04d}_helper",
            " ".join(words[(i + offset) % len(words)] for offset in range(1 + i % 4)),
        )
        for i in range(count)
    )


class _CountedName(str):
    """Case-folded tool name that records every ``term in name`` check."""

    def __new__(cls, value: str, lookups: list[int]) -> "_CountedName":
        instance = super().__new__(cls, value)
        instance.lookups = lookups
        return instance

    def casefold(self) -> "_CountedName":
        return type(self)(super().casefold(), self.lookups)

    def __contains__(self, term: object) -> bool:
        self.lookups[0] += 1
        return super().__contains__(term)


def _instrumented_name_lookups(tools: tuple[StructuredTool, ...]) -> tuple[tuple[StructuredTool, ...], list[int]]:
    lookups = [0]
    instrumented = []
    for candidate in tools:
        candidate.name = _CountedName(candidate.name, lookups)
        instrumented.append(candidate)
    return tuple(instrumented), lookups


@pytest.mark.parametrize("query", ["keywords:notebook jupyter", "keywords:JUPYTER notebook", "keywords: notebook\tJupyter notebook "])
def test_keywords_find_reordered_notebook_intent(query):
    notebook = make_tool("jupyter_notebook", "Create and edit notebooks in Jupyter")
    catalog = DeferredToolCatalog((make_tool("unrelated"), notebook))
    assert catalog.search(query) == [notebook]


def test_keywords_rank_coverage_then_name_hits_with_stable_ties():
    partial = make_tool("notebook")
    description = make_tool("editor", "Jupyter notebook")
    mixed = make_tool("jupyter", "Edit a notebook")
    first = make_tool("jupyter_notebook")
    second = make_tool("notebook_jupyter")
    catalog = DeferredToolCatalog((partial, description, mixed, first, second))
    expected = [first, second, mixed, description, partial]
    assert catalog.search("keywords:notebook jupyter") == expected
    assert catalog.search("keywords:jupyter notebook") == expected
    assert catalog.search("keywords:jupyter jupyter notebook") == expected


@pytest.mark.parametrize("query", ["keywords:", "keywords:   ", "keywords:unmatched"])
def test_keywords_empty_and_unmatched_return_empty(query):
    assert DeferredToolCatalog((make_tool("jupyter_notebook"),)).search(query) == []


def test_keywords_treat_regex_metacharacters_literally():
    literal = make_tool("literal", "Use a+b and [draft]")
    other = make_tool("aaab", "draft")
    catalog = DeferredToolCatalog((other, literal))
    assert catalog.search("keywords:a+b [draft]") == [literal]
    assert catalog.search("keywords:.*") == []
    assert catalog.search("a+b") == [other]


def test_keywords_casefold_unicode():
    tool = make_tool("strasse", "笔记本")
    assert DeferredToolCatalog((tool,)).search("keywords:STRAẞE 笔记本") == [tool]


def test_keywords_cap_preserves_catalog_order():
    tools = tuple(make_tool(f"notebook_{i}") for i in range(8))
    catalog = DeferredToolCatalog(tools)
    assert catalog.search("keywords:notebook") == list(tools[:5])
    assert catalog.search("select:" + ",".join(t.name for t in tools)) == list(tools)
    assert catalog.search("select:NOTEBOOK_0") == []


def test_keywords_bound_query_characters_and_unique_terms():
    target = make_tool("target")
    catalog = DeferredToolCatalog((target,))
    assert catalog.search("keywords:" + "x" * 256 + " target") == []
    assert catalog.search("keywords:" + " ".join(f"x{i}" for i in range(16)) + " target") == []
    assert catalog.search("keywords:" + "x " * 16 + "target") == [target]


def test_keywords_do_not_change_legacy_required_name_or_regex():
    tool = make_tool("jupyter_notebook", "Create and edit notebooks in Jupyter")
    catalog = DeferredToolCatalog((tool,))
    assert catalog.search("notebook jupyter") == []
    assert catalog.search("jupyter.*notebook") == [tool]
    assert catalog.search("+jupyter notebook") == [tool]


def test_keywords_terms_shared_by_name_and_description_count_once():
    """A term in both name and description contributes one coverage and one name hit."""
    shared = make_tool("jupyter_notebook", "Jupyter notebook editor")
    desc_only = make_tool("helper", "Read notebook jupyter and alpha files")
    catalog = DeferredToolCatalog((shared, desc_only))
    assert catalog.search("keywords:notebook jupyter alpha") == [desc_only, shared]


def test_keywords_repeated_description_only_terms_count_once():
    """Repeated words in a description do not inflate coverage."""
    once = make_tool("a_helper", "notebook")
    repeated = make_tool("z_helper", "notebook notebook notebook notebook")
    catalog = DeferredToolCatalog((once, repeated))
    assert catalog.search("keywords:notebook") == [once, repeated]
    assert catalog.search("keywords:notebook notebook") == [once, repeated]
    both = make_tool("b_editor", "notebook alpha")
    assert DeferredToolCatalog((repeated, both)).search("keywords:notebook alpha") == [both, repeated]


def test_keywords_cap_and_catalog_order_tie_breaking():
    tools = tuple(make_tool(f"t_{i:02d}", "notebook jupyter" if i >= 5 else "notebook other") for i in range(8))
    assert DeferredToolCatalog(tools).search("keywords:notebook jupyter") == [tools[5], tools[6], tools[7], tools[0], tools[1]]


def test_keywords_single_pass_matches_previous_ordering():
    """Exact ordered-result parity with the previous implementation on a diverse catalog."""
    tools = _synthetic_tools(120)
    catalog = DeferredToolCatalog(tools)
    for query in (
        "keywords:notebook jupyter search export",
        "keywords:notebook notebook jupyter",
        "keywords:export translate record",
        "keywords:sum(",
        "keywords:zzz",
    ):
        assert catalog.search(query) == _rank_catalog_keywords_before(query[9:], tools)
        assert len(catalog.search(query)) <= MAX_RESULTS


def test_keywords_single_pass_performs_one_name_lookup_per_tool_term():
    """Deterministic single-pass proof: 1,000 tools x 11 terms = 11,000 pairs.

    The previous ranker checks each (tool, term) name pair twice (name_hits plus
    coverage); the optimized ranker checks it once. Wall-clock timing lives in
    scripts/benchmark/tool_search_keywords.py so CPU contention cannot flake CI.
    """
    tools, lookups = _instrumented_name_lookups(_synthetic_tools(1000))
    catalog = DeferredToolCatalog(tools)
    terms = ("notebook", "jupyter", "search", "export", "translate", "record", "draft", "sum", "mcp", "helper", "zzz")
    query = "keywords:" + " ".join(terms)
    comparisons = len(tools) * len(terms)
    assert comparisons == 11_000

    lookups[0] = 0
    expected = _rank_catalog_keywords_before(query[len("keywords:") :], tools)
    baseline_lookups = lookups[0]

    lookups[0] = 0
    assert catalog.search(query) == expected
    assert len(expected) == MAX_RESULTS
    assert baseline_lookups == 2 * comparisons
    assert lookups[0] == comparisons


def test_keywords_promote_full_schema_through_tool_call():
    notebook = make_tool("jupyter_notebook", "Create and edit notebooks in Jupyter")
    catalog = DeferredToolCatalog((notebook,))
    search = build_tool_search_tool(catalog)
    result = search.invoke({"type": "tool_call", "id": "keyword-call", "name": "tool_search", "args": {"query": "keywords:notebook jupyter"}})
    assert result.update["promoted"] == {"catalog_hash": catalog.hash, "names": [notebook.name]}
    assert '"name": "jupyter_notebook"' in result.update["messages"][0].content
