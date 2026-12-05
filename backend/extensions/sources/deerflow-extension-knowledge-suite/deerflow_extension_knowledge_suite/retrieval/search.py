"""Scoped document and published Wiki retrieval, using the authorized catalog."""

from __future__ import annotations

import asyncio
import math
from typing import Any

from deerflow.knowledge import KnowledgeRequestContext, KnowledgeSource, RetrievalHit, RetrievalResult
from deerflow.knowledge_scope import execution_scope

from .catalog import _Dataset, _items
from .config import native_id
from .rerank import RerankedRetrievalResult, RerankSettings, diagnostic

_DOCUMENT_CONCURRENCY = 4
_MAX_SEARCH_HITS = 100


def _score(value: object) -> float | int | None:
    try:
        if type(value) in {float, int} and math.isfinite(value):
            return value
    except OverflowError:
        # JSON can contain integers outside the finite Python float range.
        pass
    return None


def _rank(hit: RetrievalHit) -> float:
    return hit.score if hit.score is not None else -math.inf


class Search:
    async def search(self, query: str) -> RetrievalResult:
        raise PermissionError("WeKnora retrieval requires a trusted KnowledgeRequestContext")

    async def _load_documents(self, ds: _Dataset, ids: list[str], documents: dict[tuple[str, str], dict[str, Any]]) -> None:
        # Cache only within this search, keyed by authorized dataset and native ID.
        missing = list(dict.fromkeys(document_id for document_id in ids if (ds.id, document_id) not in documents))
        for start in range(0, len(missing), _DOCUMENT_CONCURRENCY):
            batch = missing[start : start + _DOCUMENT_CONCURRENCY]
            tasks = [asyncio.create_task(self._document(ds, document_id)) for document_id in batch]
            try:
                values = await asyncio.gather(*tasks)
            except BaseException:
                # gather alone leaves siblings running after an ordinary error.
                # Drain them on failure/cancellation, preserving the original error.
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            documents.update(((ds.id, document_id), value) for document_id, value in zip(batch, values, strict=True))

    async def search_scoped(self, query: str, *, context: KnowledgeRequestContext) -> RetrievalResult:
        scope = execution_scope(context.scope) if context.scope is not None else {"mode": "all"}
        if scope["mode"] == "disabled":
            raise ValueError("Knowledge search is disabled for this turn")
        if not query.strip():
            raise ValueError("Knowledge query must not be empty")
        filters = {item["dataset_id"]: item["document_ids"] for item in scope.get("document_filters", [])}
        for ids in filters.values():
            for document_id in ids:
                native_id(document_id)
        datasets = await self._datasets(context)
        selected = scope["dataset_ids"] if scope["mode"] == "selected" else list(datasets)
        if not set(selected) <= datasets.keys():
            raise PermissionError("Selected WeKnora knowledge base is unavailable")
        documents: dict[tuple[str, str], dict[str, Any]] = {}
        # Validate every constrained resource before any search; no partial
        # success and no unfiltered retry if any selection fails.
        for dataset_id, ids in filters.items():
            await self._load_documents(datasets[dataset_id], ids, documents)
        hits: list[RetrievalHit] = []
        tenant_catalog = self.settings.use_platform_catalog
        rerank = self.settings.rerank

        legacy = rerank if isinstance(rerank, RerankSettings) else None

        def rerank_enabled(dataset):
            # The boolean switch uses the connection already admitted for this
            # library; the old mapping still opts in only its explicit target.
            return rerank is True or (
                legacy is not None
                and dataset.binding.connection_id == legacy.connection_id
                and dataset.binding.space.tenant_id == legacy.tenant_id
            )

        # Scores from the reranker and recall are not comparable across libraries.
        # With opt-in reorder by per-library position, not score; preserve native
        # order within each library and admit every selected library as before.
        use_native_order = any(rerank_enabled(datasets[dataset_id]) for dataset_id in selected)
        positioned: list[tuple[int, int, RetrievalHit]] = []
        diagnostic_rows: list[dict[str, Any]] = []
        outcomes: set[str] = set()
        all_applied = True
        diagnostic_total = 0
        for library_index, dataset_id in enumerate(selected):
            if not tenant_catalog and len(hits) >= _MAX_SEARCH_HITS:
                break
            ds = datasets[dataset_id]
            body: dict[str, Any] = {"query_text": query, "match_count": self.settings.match_count, "skip_context_enrichment": True}
            # The KB-bound endpoint authorizes restricted API keys and intersects
            # document IDs with this base. The global knowledge-search endpoint
            # rejects knowledge_ids for such keys; adding base targets there
            # would also widen retrieval through its union semantics.
            if dataset_id in filters:
                body["knowledge_ids"] = filters[dataset_id]
            if rerank_enabled(ds):
                body["rerank"] = legacy.request(self.settings.match_count) if legacy else {"enabled": True}
            payload = await self._request(ds.binding, "POST", f"/api/v1/knowledge-bases/{ds.native_id}/hybrid-search", json=body)
            if "rerank" in body:
                row = diagnostic(payload, dataset_id, legacy.model_id if legacy else None)
                outcomes.add(row["outcome"])
                all_applied = all_applied and row["applied"]
                diagnostic_total += 1
                if len(diagnostic_rows) < _MAX_SEARCH_HITS:
                    diagnostic_rows.append(row)
            results = _items(payload["data"])
            if len(results) > _MAX_SEARCH_HITS:
                raise RuntimeError("WeKnora response exceeds the supported result limit")
            candidates = []
            remaining = _MAX_SEARCH_HITS if tenant_catalog else _MAX_SEARCH_HITS - len(hits)
            for item in results:
                if remaining == 0:
                    break
                document_id = native_id(item.get("knowledge_id"))
                if dataset_id in filters and document_id not in filters[dataset_id]:
                    raise PermissionError("WeKnora returned evidence outside the selected documents")
                text = ds.binding.text(item.get("content"), 100_000)
                candidates.append((item, document_id, text))
                if text:
                    remaining -= 1
            await self._load_documents(ds, [document_id for _, document_id, _ in candidates], documents)
            position = 0
            for item, document_id, text in candidates:
                # SearchResult has no knowledge_base_id; the authoritative detail
                # endpoint above verifies membership even for unfiltered search.
                if not text:
                    continue
                cache_key = (dataset_id, document_id)
                title = ds.binding.text(item.get("knowledge_title") or item.get("knowledge_filename") or documents[cache_key].get("title") or documents[cache_key].get("file_name"), 500)
                source = KnowledgeSource(provider="weknora", title=title, excerpt=text, dataset_name=ds.name) if title else None
                # v0.8.3 gives offsets/chunk indexes, not a verified page or public
                # document URL. Leave locators absent instead of synthesizing them.
                hit = RetrievalHit(content=text, source=source, score=_score(item.get("score")))
                if use_native_order:
                    positioned.append((position, library_index, hit))
                    position += 1
                else:
                    hits.append(hit)
            if tenant_catalog:
                # Every admitted library participates. Limit the retained
                # hits to the best 100 after each base, with catalog order as
                # a stable tie-break and missing scores after finite scores.
                if use_native_order:
                    positioned.sort(key=lambda item: (item[0], item[1]))
                    del positioned[_MAX_SEARCH_HITS:]
                else:
                    hits.sort(key=_rank, reverse=True)
                    del hits[_MAX_SEARCH_HITS:]
                # The validated document metadata is no longer needed after
                # this base; do not retain all bases' evidence for an all search.
                for _, document_id, _ in candidates:
                    documents.pop((dataset_id, document_id), None)
        if use_native_order:
            hits = [item[2] for item in positioned]
        if diagnostic_total:
            summary = {"applied": all_applied, "outcome": next(iter(outcomes)) if len(outcomes) == 1 else "mixed", "libraries": diagnostic_rows}
            if diagnostic_total > len(diagnostic_rows):
                summary["omitted_libraries"] = diagnostic_total - len(diagnostic_rows)
            return RerankedRetrievalResult(hits=hits, meta={"rerank": summary})
        return RetrievalResult(hits=hits)

    async def entries_search(self, query: str, *, context: KnowledgeRequestContext) -> RetrievalResult:
        """Published Wiki search, using the upstream KB-bound read endpoint.

        Wiki pages can combine several source documents; v0.8.3's search API
        cannot enforce document filters. Reject them before contacting upstream.
        """
        if self.settings.use_platform_catalog:
            raise PermissionError("Wiki retrieval is not supported in WeKnora tenant catalog mode")
        scope = execution_scope(context.scope) if context.scope is not None else {"mode": "all"}
        if scope["mode"] == "disabled" or not query.strip():
            raise ValueError("Knowledge search is disabled or query is empty")
        if scope.get("document_filters"):
            raise ValueError("Wiki retrieval does not support document filters")
        datasets = await self._datasets(context)
        selected = scope["dataset_ids"] if scope["mode"] == "selected" else list(datasets)
        if not set(selected) <= datasets.keys():
            raise PermissionError("Selected WeKnora knowledge base is unavailable")
        hits = []
        for dataset_id in selected:
            ds = datasets[dataset_id]
            if not ds.wiki_enabled:
                continue
            # Wiki search is lexical, unlike document hybrid search. A model's
            # space-separated keyword combination can miss a matching title.
            # Retry only an empty successful response, within the same bound KB.
            queries = [query.strip()]
            seen = set()
            for keyword in queries:
                payload = await self._request(ds.binding, "GET", f"/api/v1/knowledgebase/{ds.native_id}/wiki/search", envelope=False, params={"q": keyword, "limit": self.settings.match_count})
                if "pages" not in payload:
                    raise RuntimeError("Invalid WeKnora Wiki response")
                pages = _items(payload["pages"])
                if len(pages) > 100:
                    raise RuntimeError("WeKnora response exceeds the supported result limit")
                if keyword == queries[0] and not pages:
                    terms = list(dict.fromkeys(term for term in query.split() if len(term) >= 2 and term != keyword))
                    queries.extend(terms[:4])
                for page in pages:
                    if page.get("knowledge_base_id") != ds.native_id:
                        raise PermissionError("WeKnora returned an entry outside the selected base")
                    if page.get("status") != "published":
                        continue
                    title = ds.binding.text(page.get("title"), 500)
                    content = ds.binding.text(page.get("summary") or page.get("content"), 100_000)
                    identity = (title, content)
                    if content and identity not in seen:
                        seen.add(identity)
                        source = KnowledgeSource(provider="weknora", title=title, excerpt=content, dataset_name=ds.name) if title else None
                        hits.append(RetrievalHit(content=content, source=source))
                if len(hits) >= 100:
                    break
            if len(hits) >= 100:
                break
        return RetrievalResult(hits=hits[:100])
