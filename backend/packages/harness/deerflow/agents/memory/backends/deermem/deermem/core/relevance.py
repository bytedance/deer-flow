"""Deterministic lexical relevance ranking for DeerMem retrieval.

Pure-Python and network-free helpers behind the optional relevance-aware
retrieval strategy (issue #4495):

- ``lexical_relevance`` — idf-weighted token overlap between a query and a
  fact's content, plus a containment signal so unsegmented (CJK) text stays
  usable without jieba;
- ``score_facts`` / ``rank_facts`` — combine lexical relevance with the
  existing fact confidence (``relevance_weight * relevance +
  (1 - relevance_weight) * confidence``);
- ``diversify`` — greedy MMR selection that demotes near-duplicate facts.

All helpers treat caller-owned fact dicts as read-only; ranking returns new
lists. Token matching is case-insensitive with prefix matching for shared
stems (``database``/``databases``), mirroring the retrieval layer's
dependency-free style.
"""

from __future__ import annotations

import heapq
import math
from collections import defaultdict
from collections.abc import Iterator
from itertools import islice
from typing import Any

from .word_runs import iter_word_runs

try:
    import jieba

    _jieba_available = True
except ImportError:  # pragma: no cover - exercised via the tokenizer fallback
    _jieba_available = False


#: A token pair overlaps when the tokens are equal or one is a prefix of the
#: other (minimum 4 characters so short words do not over-match).
_PREFIX_MATCH_MIN_CHARS = 4

#: Shared bound for lexical ranking and near-duplicate similarity.
_SIMILARITY_TOKEN_BUDGET = 128
_TEXT_CHAR_BUDGET = 4096


def warm_tokenizer() -> None:
    """Load the optional segmenter's dictionary off the first-request path."""
    if _jieba_available:
        jieba.initialize()


def cjk_token(part: str) -> list[str]:
    """Character-level tokens for one unsegmented CJK run.

    Single characters stay single; longer runs become character bigrams.
    Shared with the FTS5 retrieval index so both strategies agree on Chinese.
    """
    if len(part) == 1:
        return [part]
    return [part[index : index + 2] for index in range(len(part) - 1)]


def iter_fallback_tokens(text: str) -> Iterator[str]:
    """Split text into words and CJK bigrams without jieba.

    Words of any script stay whole (accented Latin, Cyrillic, Hangul, Devanagari
    with its vowel marks, ...); a change of script ends a word, so a Latin
    identifier next to kana or Hangul is still its own token.
    """
    for is_cjk, run in iter_word_runs(text):
        if is_cjk:
            yield from cjk_token(run)
        else:
            yield run


def tokenize(text: str) -> list[str]:
    """Tokenize at most 4096 characters into at most 128 relevance tokens.

    Jieba tokens without a letter or digit are dropped and do not use the 128-token budget.

    Space-free CJK text without jieba falls back to character bigrams so
    Chinese queries still produce deterministic token overlap.
    """
    if not text:
        return []
    lowered = text[:_TEXT_CHAR_BUDGET].strip().lower()
    if _jieba_available:
        # jieba emits punctuation as standalone tokens; drop them like the
        # fallback does so they neither count as matches nor eat the budget.
        tokens = (token for token in jieba.cut(lowered) if any(char.isalnum() for char in token))
        return list(islice(tokens, _SIMILARITY_TOKEN_BUDGET))
    return list(islice(iter_fallback_tokens(lowered), _SIMILARITY_TOKEN_BUDGET))


def build_idf(corpus: list[list[str]]) -> dict[str, float]:
    """Smoothed inverse document frequency over a token corpus.

    Tokens shared by every document get the smallest weight (1.0); rarer
    tokens get larger weights. Tokens absent from the corpus are handled by
    ``lexical_relevance`` with the default weight.
    """
    document_count = len(corpus)
    if document_count == 0:
        return {}
    document_frequency: dict[str, int] = {}
    for tokens in corpus:
        for token in set(tokens):
            document_frequency[token] = document_frequency.get(token, 0) + 1
    return {token: math.log((document_count + 1) / (frequency + 1)) + 1.0 for token, frequency in document_frequency.items()}


def lexical_relevance(
    query: str,
    content: str,
    *,
    idf: dict[str, float] | None = None,
) -> float:
    """IDF-weighted query coverage in ``[0, 1]``.

    A containment signal (whole query inside the content, or vice versa)
    contributes one matched unit so unsegmented text such as CJK
    content still scores above zero without a segmenter.
    """
    query_text = (query or "")[:_TEXT_CHAR_BUDGET].strip().lower()
    return _lexical_relevance(query_text, tokenize(query_text), content, idf=idf)


def _lexical_relevance(query_text: str, query_tokens: list[str], content: str, *, idf: dict[str, float] | None) -> float:
    """Score coverage of a prepared query against bounded content tokens."""
    content_text = (content or "")[:_TEXT_CHAR_BUDGET].strip().lower()
    if not query_text or not content_text:
        return 0.0

    content_tokens = tokenize(content_text)
    containment = (query_text in content_text) or (content_text in query_text)
    if not query_tokens and not containment:
        return 0.0

    weights = idf or {}
    content_set = set(content_tokens)
    prefix_buckets: dict[str, list[str]] = {}
    for content_token in content_set:
        if len(content_token) >= _PREFIX_MATCH_MIN_CHARS:
            prefix_buckets.setdefault(content_token[:_PREFIX_MATCH_MIN_CHARS], []).append(content_token)
    # Each distinct query token contributes its squared IDF at most once.
    # Compare the matched-query norm to the complete-query norm: repetition
    # cannot replace missing terms, and the result needs no clipping. The
    # norm ratio keeps useful partial matches competitive in confidence blends.
    matched_weight = total_weight = 1.0 if containment else 0.0
    for token in dict.fromkeys(query_tokens):
        weight = weights.get(token, 1.0) ** 2
        total_weight += weight
        # Sharing four characters only narrows the candidate set. Count a
        # match only when one complete token is a prefix of the other.
        if token in content_set or (len(token) >= _PREFIX_MATCH_MIN_CHARS and any(token.startswith(candidate) or candidate.startswith(token) for candidate in prefix_buckets.get(token[:_PREFIX_MATCH_MIN_CHARS], ()))):
            matched_weight += weight
    return math.sqrt(matched_weight / total_weight) if total_weight > 0.0 else 0.0


def _coerce_confidence(fact: dict[str, Any]) -> float:
    try:
        value = float(fact.get("confidence"))
        if not math.isfinite(value):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return min(1.0, max(0.0, value))


def score_facts(
    facts: list[dict[str, Any]],
    query: str,
    *,
    relevance_weight: float = 0.5,
    idf: dict[str, float] | None = None,
) -> list[tuple[float, dict[str, Any]]]:
    """Return ``(combined_score, fact)`` pairs sorted descending (no mutation).

    ``relevance_weight == 0`` short-circuits to the legacy confidence-only
    ordering without computing relevance.
    """
    if relevance_weight <= 0.0:
        return [
            (confidence, fact)
            for confidence, fact in sorted(
                ((_coerce_confidence(fact), fact) for fact in facts),
                key=lambda pair: pair[0],
                reverse=True,
            )
        ]

    query_text = (query or "")[:_TEXT_CHAR_BUDGET].strip().lower()
    query_tokens = tokenize(query_text)
    scored: list[tuple[float, dict[str, Any]]] = []
    for fact in facts:
        content = fact.get("content")
        relevance = _lexical_relevance(query_text, query_tokens, content, idf=idf) if isinstance(content, str) else 0.0
        confidence = _coerce_confidence(fact)
        combined = relevance_weight * relevance + (1.0 - relevance_weight) * confidence
        scored.append((combined, fact))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored


def rank_facts(
    facts: list[dict[str, Any]],
    query: str,
    *,
    relevance_weight: float = 0.5,
    idf: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Convenience wrapper: ``score_facts`` without the scores."""
    return [fact for _, fact in score_facts(facts, query, relevance_weight=relevance_weight, idf=idf)]


def diversify(
    scored: list[tuple[float, dict[str, Any]]],
    *,
    similarity_weight: float,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Greedy MMR over ``(score, fact)`` pairs; returns facts (no mutation).

    ``similarity_weight == 0`` returns the score order unchanged.
    """
    ordered = iter_diversify(scored, similarity_weight=similarity_weight)
    return list(islice(ordered, max(0, limit))) if limit is not None else list(ordered)


def iter_diversify(scored: list[tuple[float, dict[str, Any]]], *, similarity_weight: float) -> Iterator[dict[str, Any]]:
    """Lazy MMR: tokenize each fact once and update penalties once per pick.

    Consumers can stop at their result or token budget without ranking the rest.
    Equal adjusted scores retain their input order.
    """
    if similarity_weight <= 0.0:
        yield from (fact for _, fact in scored)
        return
    n = len(scored)
    if n == 0:
        return
    scores = [score for score, _ in scored]
    if not math.isfinite(similarity_weight) or any(math.isnan(score) for score in scores):
        token_sets = [set(tokenize(fact["content"])) if isinstance(fact.get("content"), str) else set() for _, fact in scored]
        remaining = list(range(n))
        penalties = [0.0] * n
        while remaining:
            best_index = 0
            best_adjusted = -math.inf
            for index, fact_index in enumerate(remaining):
                adjusted = scores[fact_index] - similarity_weight * penalties[fact_index]
                if adjusted > best_adjusted:
                    best_adjusted = adjusted
                    best_index = index
            picked_index = remaining.pop(best_index)
            yield scored[picked_index][1]
            picked_tokens = token_sets[picked_index]
            for fact_index in remaining:
                tokens = token_sets[fact_index]
                similarity = len(tokens & picked_tokens) / len(tokens | picked_tokens) if tokens and picked_tokens else 0.0
                penalties[fact_index] = max(penalties[fact_index], similarity)
        return

    # Yield the highest-scoring fact before tokenizing or indexing the corpus so
    # single-item callers avoid all tokenization and index setup work.
    first_index = 0
    best_score = -math.inf
    for idx, score in enumerate(scores):
        if score > best_score:
            best_score = score
            first_index = idx
    yield scored[first_index][1]
    if n == 1:
        return

    token_sets = [set(tokenize(fact["content"])) if isinstance(fact.get("content"), str) else set() for _, fact in scored]
    token_lens = [len(ts) for ts in token_sets]
    postings: dict[str, list[int]] = defaultdict(list)
    for idx, ts in enumerate(token_sets):
        if idx != first_index:
            for tok in ts:
                postings[tok].append(idx)

    selected = [False] * n
    selected[first_index] = True
    penalties = [0.0] * n
    # Adjusted scores only decrease as penalties grow, so a lazy max-heap yields
    # exact greedy MMR picks while breaking ties by earliest input index.
    heap = [(-scores[idx], idx) for idx in range(n) if idx != first_index]
    heapq.heapify(heap)
    picked_index = first_index

    while heap:
        picked_tokens = token_sets[picked_index]
        picked_len = token_lens[picked_index]
        if picked_len:
            overlaps: dict[int, int] = {}
            for tok in picked_tokens:
                plist = postings.get(tok)
                if not plist:
                    continue
                live: list[int] = []
                for idx in plist:
                    if not selected[idx]:
                        overlaps[idx] = overlaps.get(idx, 0) + 1
                        live.append(idx)
                if len(live) != len(plist):
                    if live:
                        postings[tok] = live
                    else:
                        del postings[tok]
            for idx, inter in overlaps.items():
                similarity = inter / (token_lens[idx] + picked_len - inter)
                if similarity > penalties[idx]:
                    penalties[idx] = similarity

        while True:
            neg_stale, idx = heapq.heappop(heap)
            cur_adjusted = scores[idx] - similarity_weight * penalties[idx]
            if -cur_adjusted == neg_stale:
                picked_index = idx
                break
            heapq.heappush(heap, (-cur_adjusted, idx))

        selected[picked_index] = True
        yield scored[picked_index][1]


def order_facts_for_query(
    facts: list[dict[str, Any]],
    query: str,
    *,
    relevance_weight: float = 0.5,
    diversity_weight: float = 0.0,
    idf: dict[str, float] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Score by relevance+confidence, then diversify; used by search/injection."""
    scored = score_facts(facts, query, relevance_weight=relevance_weight, idf=idf)
    return diversify(scored, similarity_weight=diversity_weight, limit=limit)
