"""Opt-in wall-clock benchmark for deferred keyword tool ranking.

Excluded from pytest collection by its filename. Run from ``backend/`` with the
explicit opt-in gate::

    PYTHONPATH="packages/harness:packages/extension-api:." \\
        DEERFLOW_KEYWORD_SEARCH_BENCHMARK=1 \\
        python scripts/benchmark/tool_search_keywords.py

Compares the previous double-scan ranker against the single-pass ranker over
1,000 synthetic tools and 11 distinct query terms (median of 9 batches x 20
calls each). Wall-clock timings react to CPU contention between phases, so they
stay here instead of in the unit-test gate.
"""

from __future__ import annotations

import os
from statistics import median
from time import perf_counter_ns

from langchain_core.tools import StructuredTool

from deerflow.tools.builtins import tool_search as tool_search_module
from deerflow.tools.builtins.tool_search import (
    MAX_KEYWORD_QUERY_CHARS,
    MAX_KEYWORD_QUERY_TERMS,
    MAX_RESULTS,
    DeferredToolCatalog,
)

WORDS = ("notebook", "jupyter", "search", "export", "translate", "record", "draft", "sum")
TERMS = (*WORDS, "mcp", "helper", "zzz")
QUERY = "keywords:" + " ".join(TERMS)
BATCHES = 9
CALLS_PER_BATCH = 20


def _make_tool(name: str, description: str = "A deferred tool.") -> StructuredTool:
    return StructuredTool.from_function(lambda query="": query, name=name, description=description)


def _synthetic_tools(count: int) -> tuple[StructuredTool, ...]:
    return tuple(
        _make_tool(
            f"mcp_{i:04d}_{WORDS[i % 4]}" if i % 3 else f"mcp_{i:04d}_helper",
            " ".join(WORDS[(i + offset) % len(WORDS)] for offset in range(1 + i % 4)),
        )
        for i in range(count)
    )


def _rank_catalog_keywords_before(query: str, tools: tuple[StructuredTool, ...]) -> list[StructuredTool]:
    """Previous double-scan implementation from upstream/main."""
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


def _median_ms(rank, catalog: DeferredToolCatalog, query: str, expected: list[StructuredTool]) -> float:
    original = tool_search_module._rank_catalog_keywords
    tool_search_module._rank_catalog_keywords = rank
    try:
        assert catalog.search(query) == expected
        samples = []
        for _ in range(BATCHES):
            start = perf_counter_ns()
            for _ in range(CALLS_PER_BATCH):
                catalog.search(query)
            samples.append((perf_counter_ns() - start) / CALLS_PER_BATCH / 1e6)
        return median(samples)
    finally:
        tool_search_module._rank_catalog_keywords = original


def main() -> None:
    if os.environ.get("DEERFLOW_KEYWORD_SEARCH_BENCHMARK") != "1":
        raise SystemExit("Set DEERFLOW_KEYWORD_SEARCH_BENCHMARK=1 to run the opt-in timing benchmark.")

    catalog = DeferredToolCatalog(_synthetic_tools(1000))
    expected = _rank_catalog_keywords_before(QUERY[len("keywords:") :], catalog.tools)
    before = _median_ms(_rank_catalog_keywords_before, catalog, QUERY, expected)
    after = _median_ms(tool_search_module._rank_catalog_keywords, catalog, QUERY, expected)
    print(f"before (double scan): {before:.3f} ms")
    print(f"after (single pass): {after:.3f} ms")
    print(f"ratio: {before / after:.2f}x")


if __name__ == "__main__":
    main()
