"""FTS5-based retrieval engine for DeerMem.

Provides BM25 full-text search over stored facts with:
- jieba Chinese tokenization (optional, falls back to CJK character bigrams)
- FTS5 MATCH syntax support (AND/OR/NOT/phrase/prefix) with fallback
- Time-decay + confidence-weighted ranking
- Category filtering
- Scope (user_id) isolation

``FTS5Retrieval`` is the low-level SQLite engine.  The storage integration is
owned by ``FTS5RetrievalAdapter``, which implements ``storage.RetrievalPort``
without importing storage and creating a circular dependency.
"""

from __future__ import annotations

import heapq
import json
import logging
import math
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .paths import retrieval_index_directory
from .relevance import iter_fallback_tokens
from .word_runs import is_cjk_char

logger = logging.getLogger(__name__)

# ── Scoring weights ──────────────────────────────────────────────────
#
# SQLite FTS5 ``bm25(memory_fts)`` (no positional params → defaults K1=1.2,
# B=0.75) returns a negative value whose magnitude scales with document
# relevance.  Critically the function takes positional params in order
# ``(table, k1, b, *column_weights)``: the original code passed
# ``bm25(..., 0.0, 0.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0)``, which set **k1 = 0**
# and silently zeroed out the entire BM25 score (disabled tf saturation),
# collapsing ranking to ``confidence * _CONFIDENCE_WEIGHT``.  Use the
# no-arg form so SQLite defaults apply and BM25 is actually scored.
_CONFIDENCE_WEIGHT = 0.2


# ── jieba (optional) ──────────────────────────────────────────────────

try:
    import jieba

    _jieba_available = True
except ImportError:
    _jieba_available = False


def _tokenize(text: str) -> list[str]:
    """Tokenize text: jieba for Chinese, the shared fallback otherwise.

    Without jieba, words are split by script the same way the relevance
    ranker splits them: a word of any script stays whole, a change of script
    ends a word, and CJK runs become character bigrams.  Indexing and querying
    share this function, so unsegmented Chinese text and a Latin word next to
    kana or Hangul stay matchable in the default (dependency-free) install.
    """
    if not text or not text.strip():
        return []
    if _jieba_available:
        return [t for t in jieba.cut(text) if t.strip()]
    return list(iter_fallback_tokens(text))


# ── FTS5 query preprocessing ──────────────────────────────────────────

_FTS5_ADVANCED_RE = re.compile(
    r"(\bAND\b|\bOR\b|\bNOT\b|\bNEAR\b"
    r'|"\w.*?"'  # phrase "..."
    r"|\w+\*"  # prefix prefix*
    r"|\(.*?\))"  # group (...)
)


def _is_advanced_query(query: str) -> bool:
    """Detect whether the query uses FTS5 advanced syntax."""
    return bool(_FTS5_ADVANCED_RE.search(query))


def _quote_fallback_token(token: str) -> str:
    """Quote one token for the OR query, prefixing single CJK characters.

    The fallback index stores CJK runs as character bigrams, so a one-character
    query (``重``) has no equal token to match.  ``"重"*`` is an FTS5 prefix
    phrase: it matches every indexed token that *starts with* that character,
    which covers the bigram ``重试`` and still matches a standalone ``重`` token
    when the content held an isolated single character.  It does not reach a
    character that only occurs later inside a bigram, so ``务`` does not match
    the ``任务`` token; that residual gap is accepted instead of widening the
    prefix.  Multi-character tokens keep the plain quoted phrase so their
    semantics do not change.  Double quotes inside a token are the FTS5 escape
    sequence for a literal quote.
    """
    escaped = token.replace(chr(34), chr(34) * 2)
    if len(token) == 1 and is_cjk_char(token):
        return f'"{escaped}"*'
    return f'"{escaped}"'


_FTS5_OPERATORS = frozenset({"AND", "OR", "NOT", "NEAR"})


def _format_advanced_operand(tokens: list[str], *, prefix: bool) -> str:
    """Render tokenized operand tokens as one FTS5 atom.

    Tokens produced from a single operand were contiguous in the content, so a
    multi-token operand becomes a phrase rather than independent terms; the
    surrounding FTS5 operators and grouping stay intact.  A single CJK
    character keeps the fallback query's prefix expansion because the index
    stores Han runs as bigrams.
    """
    if len(tokens) == 1:
        token = tokens[0].replace(chr(34), chr(34) * 2)
        if prefix or (len(tokens[0]) == 1 and is_cjk_char(tokens[0])):
            return f'"{token}"*'
        return f'"{token}"'
    phrase = " ".join(tokens).replace(chr(34), chr(34) * 2)
    return f'"{phrase}"*' if prefix else f'"{phrase}"'


def _advanced_operand_tokens(text: str) -> list[str]:
    return [token for token in _tokenize(text) if any(char.isalnum() for char in token)]


def _rewrite_advanced_query(query: str) -> str:
    """Tokenize advanced-query operands the same way as the FTS5 index.

    ``search`` used to pass advanced FTS5 syntax straight to MATCH.  Once the
    fallback tokenizer splits mixed-script words, a raw operand such as
    ``Python에서`` no longer equals any indexed token, so phrases, AND and NOT
    silently stopped matching the facts they describe.  Rewrite only operand
    text, preserving operators, column filters, parentheses, phrase quotes and
    prefix ``*``, so each operand becomes the phrase the index actually stores.
    """
    out: list[str] = []
    index = 0
    length = len(query)
    while index < length:
        char = query[index]
        if char.isspace() or char in "()":
            out.append(char)
            index += 1
            continue
        if char == '"':
            end = index + 1
            content: list[str] = []
            while end < length:
                if query[end] == '"':
                    if end + 1 < length and query[end + 1] == '"':
                        content.append('"')
                        end += 2
                        continue
                    end += 1
                    break
                content.append(query[end])
                end += 1
            else:
                # Unterminated phrase: leave it verbatim so MATCH reports the
                # same syntax error and the tokenized fallback still runs.
                out.append(query[index:])
                break
            prefix = end < length and query[end] == "*"
            original = query[index : end + (1 if prefix else 0)]
            tokens = _advanced_operand_tokens("".join(content))
            out.append(_format_advanced_operand(tokens, prefix=prefix) if tokens else original)
            index = end + (1 if prefix else 0)
            continue
        start = index
        brace = False
        while index < length:
            current = query[index]
            if current == "{" and index == start:
                brace = True
                index += 1
                continue
            if brace:
                index += 1
                if current == "}":
                    brace = False
                continue
            if current.isspace() or current in '()"':
                break
            index += 1
        term = query[start:index]
        if term in _FTS5_OPERATORS:
            out.append(term)
            continue
        # A trailing colon is a column prefix waiting for a phrase or group
        # (``content:"..."`` / ``content:(...)``); leave it untouched.
        if term.endswith(":"):
            out.append(term)
            continue
        prefix = term.endswith("*")
        base = term[:-1] if prefix else term
        column, separator, body = base.rpartition(":")
        if not separator or not column or not body:
            column, separator, body = "", "", base
        tokens = _advanced_operand_tokens(body)
        if not tokens:
            out.append(term)
            continue
        out.append(f"{column}{separator}{_format_advanced_operand(tokens, prefix=prefix)}")
    return "".join(out)


# SQLite reports a malformed FTS5 MATCH expression as ``OperationalError``
# (SQLITE_ERROR), the same exception type it uses for environment failures such
# as "database is locked" or "disk I/O error". The exception type therefore
# cannot decide whether a tokenized retry is safe; only the parser messages can.
_QUERY_SYNTAX_ERROR_MESSAGES = (
    "fts5: syntax error",
    "unterminated string",
    "unknown special query",
)

# Columns of the derived index. ``no such column`` is ambiguous: an advanced
# query can reference an unknown column (``typo:alpha``), but the same message
# also means the index schema drifted away from what this code inserts and
# selects. Only a missing *schema* column is an index failure; a missing query
# column still downgrades to the tokenized retry.
_INDEX_SCHEMA_COLUMNS = frozenset(
    {
        "doc_id",
        "content",
        "raw_content",
        "category",
        "scope_user",
        "scope_agent",
        "created_at",
        "confidence",
        "source",
        "fact_json",
    }
)
# The reported name is not limited to ASCII identifiers: SQLite echoes whatever
# the query wrote, so ``城市:上海`` reports ``no such column: 城市`` and
# ``123abc:term`` reports a digit-leading name. Capture the whole name after any
# table qualifier and let the schema set -- not the character set -- decide
# whether this is drift or a malformed query.
_NO_SUCH_COLUMN_RE = re.compile(r"no such column: (?:[^.\s]+\.)*(.+?)\s*$")


def _missing_column(error: sqlite3.OperationalError) -> str | None:
    """Return the column named by a ``no such column`` error, if any."""
    match = _NO_SUCH_COLUMN_RE.search(str(error))
    return match.group(1).lower() if match else None


def _is_fts5_syntax_error(error: sqlite3.OperationalError) -> bool:
    """Whether the query text, not the index, caused the SQLite error."""
    message = str(error).lower()
    if any(marker in message for marker in _QUERY_SYNTAX_ERROR_MESSAGES):
        return True
    missing = _missing_column(error)
    return missing is not None and missing not in _INDEX_SCHEMA_COLUMNS


def _build_fallback_query(query: str) -> str:
    """Convert natural-language query to FTS5 OR query (fallback strategy)."""
    tokens = [token for token in _tokenize(query) if any(char.isalnum() for char in token)]
    if not tokens:
        return ""
    # Quote each token so punctuation in natural-language input cannot become
    # an FTS5 operator or syntax error.
    return " OR ".join(_quote_fallback_token(token) for token in tokens)


# ── Core retrieval engine ─────────────────────────────────────────────


class FTS5Retrieval:
    """SQLite FTS5-based retrieval engine.

    Query strategy:
      1. Advanced FTS5 syntax -> pass through to MATCH
      2. Natural language -> jieba tokenize + OR join
      3. Syntax error -> fall back to tokenized OR query
      4. Still fails -> return empty
      5. Index errors (locked, I/O, unusable) -> propagate, never empty

    Ranking:
      BM25 score × time_decay + confidence × 0.2
    """

    def __init__(self, db_path: str | Path = ":memory:"):
        self._db_path = str(db_path)
        # Gateway runs tool calls via asyncio.to_thread / ThreadPoolExecutor;
        # SQLite connections are not safe to share across threads even when the
        # top-level instance is single-process. We pick two defensive layers:
        #   1. ``check_same_thread=False`` so a connection created in thread A
        #      is accessible from thread B (libsqlite itself is reentrant under
        #      a serialised wrapper, see #4208 hot-path discussion).
        #   2. ``_lock`` guards all mutating sqlite calls so concurrent callers
        #      serialise through here (prevents interleaved writes / FTS5 index
        #      reorderings). Callers from outside instance methods MUST enter
        #      the lock via the public API and not bypass into ``self._conn``.
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._lock = threading.RLock()
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    def _init_schema(self) -> None:
        conn = self._conn
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                doc_id UNINDEXED,
                content,
                raw_content UNINDEXED,
                category UNINDEXED,
                scope_user UNINDEXED,
                scope_agent UNINDEXED,
                created_at UNINDEXED,
                confidence UNINDEXED,
                source UNINDEXED,
                fact_json UNINDEXED,
                tokenize='unicode61'
            )
            """
        )
        conn.commit()

    # ── Index operations ───────────────────────────────────────────────

    def _preprocess_content(self, content: str) -> str:
        """Preprocess content for indexing: segment CJK so queries can match.

        Must stay aligned with the query side (``_build_fallback_query``); both
        go through ``_tokenize`` so index and query agree on Chinese without
        jieba.
        """
        if not content:
            return ""
        return " ".join(_tokenize(content))

    def _row_from_document(self, document: dict[str, Any]) -> tuple[Any, ...]:
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        return (
            document["fact_id"],
            self._preprocess_content(document["content"]),
            document["content"],
            document["category"],
            document["scope_user"],
            document["scope_agent"],
            document.get("created_at") or now,
            document.get("confidence", 0.5),
            document.get("source"),
            json.dumps(document.get("fact_data"), ensure_ascii=False, default=str),
        )

    def index_fact(
        self,
        fact_id: str,
        content: str,
        category: str = "context",
        confidence: float = 0.5,
        created_at: str | None = None,
        scope_user: str | None = None,
        scope_agent: str | None = None,
        source: str | None = None,
        fact_data: dict[str, Any] | None = None,
    ) -> None:
        """Insert or update a fact in the FTS5 index."""
        row = self._row_from_document(
            {
                "fact_id": fact_id,
                "content": content,
                "category": category,
                "scope_user": scope_user or "",
                "scope_agent": scope_agent or "",
                "created_at": created_at,
                "confidence": confidence,
                "source": source,
                "fact_data": fact_data,
            }
        )
        with self._lock, self._conn as conn:
            # FTS5 requires explicit deletion before replacing a document.
            conn.execute("DELETE FROM memory_fts WHERE doc_id = ?", (fact_id,))
            conn.execute(
                """
                INSERT INTO memory_fts(
                    doc_id, content, raw_content, category, scope_user, scope_agent,
                    created_at, confidence, source, fact_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )

    def replace_documents(self, documents: list[dict[str, Any]], *, scopes: list[tuple[str, str]] | None = None) -> None:
        """Atomically replace all or selected scope rows in one transaction."""
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                if scopes is None:
                    conn.execute("DELETE FROM memory_fts")
                else:
                    conn.executemany(
                        "DELETE FROM memory_fts WHERE scope_user = ? AND scope_agent = ?",
                        scopes,
                    )
                conn.executemany(
                    """
                    INSERT INTO memory_fts(
                        doc_id, content, raw_content, category, scope_user, scope_agent,
                        created_at, confidence, source, fact_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [self._row_from_document(document) for document in documents],
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def remove_fact(self, fact_id: str) -> None:
        """Remove a fact from the FTS5 index."""
        with self._lock:
            conn = self._conn
            conn.execute("DELETE FROM memory_fts WHERE doc_id = ?", (fact_id,))
            conn.commit()

    def clear_index(self) -> None:
        """Clear the entire FTS5 index."""
        with self._lock:
            conn = self._conn
            conn.execute("DELETE FROM memory_fts")
            conn.commit()

    def clear_scope(self, *, scope_user: str, scope_agent: str) -> None:
        """Clear one exact adapter scope without affecting other users."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM memory_fts WHERE scope_user = ? AND scope_agent = ?",
                (scope_user, scope_agent),
            )
            self._conn.commit()

    def rebuild_from_facts(
        self,
        facts: list[dict[str, Any]],
        *,
        scope_user: str | None = None,
        scope_agent: str | None = None,
    ) -> None:
        """Rebuild the entire index from a list of fact dicts."""
        with self._lock:
            conn = self._conn
            try:
                conn.execute("BEGIN")
                conn.execute("DELETE FROM memory_fts")
                for fact in facts:
                    fact_id = fact.get("id", "")
                    content = fact.get("content", "")
                    if not fact_id or not isinstance(content, str) or not content:
                        continue
                    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                    conn.execute(
                        """
                        INSERT INTO memory_fts(
                            doc_id, content, raw_content, category, scope_user, scope_agent,
                            created_at, confidence, source, fact_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            fact_id,
                            self._preprocess_content(content),
                            content,
                            fact.get("category", "context"),
                            scope_user or "",
                            scope_agent or "",
                            fact.get("createdAt") or now,
                            fact.get("confidence", 0.5),
                            fact.get("source"),
                            json.dumps(fact, ensure_ascii=False, default=str),
                        ),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    # ── Search ─────────────────────────────────────────────────────────

    def search(
        self,
        query: str,
        *,
        scope_user: str | None = None,
        scope_agent: str | None = None,
        category: str | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """FTS5 BM25 search with category and scope filtering.

        Returns list of fact dicts (id, content, category, confidence,
        createdAt, source, score, bm25_score) sorted by relevance.

        An empty list means no match, or an empty/invalid request; an index
        failure raises instead of returning an empty result.

        Raises:
            sqlite3.DatabaseError: the index is unavailable (locked, corrupt,
                or schema drift); a locked or drifted index raises the
                ``sqlite3.OperationalError`` subtype, corruption raises the
                broader base class.
        """
        import time

        _t0 = time.perf_counter()
        if not query or not query.strip() or top_k <= 0:
            logger.debug("FTS5Retrieval.search: skipped (empty/invalid) query=%r top_k=%d", query, top_k)
            return []

        query = query.strip()

        # Determine query strategy
        if _is_advanced_query(query):
            fts5_query = _rewrite_advanced_query(query)
            strategy = "advanced"
        else:
            fts5_query = _build_fallback_query(query)
            strategy = "tokenized"
        logger.debug(
            "FTS5Retrieval.search: query=%r strategy=%r fts5_query=%r scope_user=%r scope_agent=%r category=%r top_k=%d",
            query,
            strategy,
            fts5_query,
            scope_user,
            scope_agent,
            category,
            top_k,
        )

        # Try search
        try:
            results = self._execute_search(fts5_query, scope_user, scope_agent, category, top_k)
        except sqlite3.OperationalError as e:
            # A missing schema column is ambiguous on an advanced query: SQLite
            # reports an unknown field filter (``notes.category:alpha``) the same
            # way as a stale index, and stripping the qualifier leaves a name that
            # is a real index column. Try the tokenized form first; a genuinely
            # missing column fails that retry too, and its error is what surfaces.
            missing = _missing_column(e)
            fallback = _build_fallback_query(query) if strategy == "advanced" else ""
            if missing is None or not fallback or fallback == fts5_query:
                raise
            logger.debug(
                "FTS5Retrieval.search: missing column %r may be a query field, retrying with tokenized fts5_query=%r",
                missing,
                fallback,
            )
            results = self._execute_search(fallback, scope_user, scope_agent, category, top_k)
            if results is None:
                return []
            return results
        if results is not None:
            logger.debug(
                "FTS5Retrieval.search: strategy=%r returned %d results in %.1fms",
                strategy,
                len(results),
                (time.perf_counter() - _t0) * 1000,
            )
            return results

        # Fallback: advanced syntax error -> tokenized OR
        if strategy == "advanced":
            fallback = _build_fallback_query(query)
            if fallback and fallback != fts5_query:
                logger.debug("FTS5Retrieval.search: advanced syntax failed, retrying with tokenized fts5_query=%r", fallback)
                results = self._execute_search(fallback, scope_user, scope_agent, category, top_k)
                if results is not None:
                    logger.debug(
                        "FTS5Retrieval.search: tokenized fallback returned %d results in %.1fms",
                        len(results),
                        (time.perf_counter() - _t0) * 1000,
                    )
                    return results

        logger.debug(
            "FTS5Retrieval.search: returning [] (no path produced results) in %.1fms",
            (time.perf_counter() - _t0) * 1000,
        )
        return []

    def _execute_search(
        self,
        fts5_query: str,
        scope_user: str | None,
        scope_agent: str | None,
        category: str | None,
        top_k: int,
    ) -> list[dict[str, Any]] | None:
        """Execute FTS5 query. Return None on syntax error; other SQLite errors propagate.

        Raises:
            sqlite3.DatabaseError: the derived index cannot answer -- locked,
                unreadable, or its schema no longer matches this code. Locked
                or drifted indexes raise the ``sqlite3.OperationalError``
                subtype; corruption raises the broader base class. Only the
                caller decides whether to log and fall back to canonical facts.
        """
        if not fts5_query:
            return []

        conditions = ["memory_fts MATCH ?"]
        params: list[Any] = [fts5_query]

        if scope_user:
            conditions.append("scope_user = ?")
            params.append(scope_user)
        if scope_agent:
            conditions.append("scope_agent = ?")
            params.append(scope_agent)
        if category:
            conditions.append("category = ?")
            params.append(category)

        where_clause = " AND ".join(conditions)

        # Stable heap selection uses this BM25 order to break composite score ties.
        sql = f"""
            SELECT doc_id, content, raw_content, category, scope_user, scope_agent,
                   created_at, confidence, source, fact_json,
                   bm25(memory_fts) AS bm25_score
            FROM memory_fts
            WHERE {where_clause}
            ORDER BY bm25_score
        """

        matched_count = 0

        def score_matches(cursor: sqlite3.Cursor) -> Iterator[tuple[float, sqlite3.Row]]:
            nonlocal matched_count
            for row in cursor:
                matched_count += 1
                score = self._compute_final_score(bm25_score=-row["bm25_score"], confidence=row["confidence"], created_at=row["created_at"])
                yield score, row

        with self._lock:
            try:
                # Hold the shared connection lock through cursor iteration and
                # composite scoring of every match. The heap bounds retained
                # rows, while lock time grows with the match count.
                with closing(self._conn.execute(sql, params)) as cursor:
                    cursor.row_factory = sqlite3.Row
                    rows = heapq.nlargest(top_k, score_matches(cursor), key=lambda item: item[0])
            except sqlite3.OperationalError as e:
                # Only a malformed MATCH expression may downgrade to the tokenized
                # retry. A locked, broken, or drifted index must not masquerade as
                # "no matching memory"; raise it and let the caller log once and
                # fall back to canonical Markdown facts.
                if _is_fts5_syntax_error(e):
                    logger.debug("FTS5 query syntax error: %s (query: %s)", e, fts5_query)
                    return None
                missing = _missing_column(e)
                if missing is not None:
                    raise sqlite3.OperationalError(f"FTS5 retrieval index schema is stale (missing column {missing!r}); rebuild the index: {e}") from e
                raise

        results: list[dict[str, Any]] = []
        for score, row in rows:
            (
                doc_id,
                indexed_content,
                raw_content,
                cat,
                s_user,
                s_agent,
                created_at,
                confidence,
                source,
                fact_json,
                bm25_score,
            ) = row

            fact: dict[str, Any] = {}
            if fact_json:
                try:
                    decoded = json.loads(fact_json)
                    if isinstance(decoded, dict):
                        fact = decoded
                except (TypeError, ValueError):
                    logger.debug("FTS5 fact metadata was not valid JSON for doc_id=%r", doc_id)
            fact.setdefault("id", doc_id)
            fact.setdefault("content", raw_content if raw_content is not None else indexed_content)
            fact.setdefault("category", cat)
            fact.setdefault("confidence", confidence)
            fact.setdefault("createdAt", created_at)
            fact.setdefault("source", source if source is not None else "fts5")
            fact["score"] = score
            fact["bm25_score"] = -bm25_score
            results.append(fact)

        logger.debug(
            "FTS5 composite top-k: fts5_query=%r scope_user=%r scope_agent=%r category=%r matched=%d retained=%d bm25=%s",
            fts5_query,
            scope_user,
            scope_agent,
            category,
            matched_count,
            len(rows),
            [(r["id"], r["bm25_score"]) for r in results[:10]],
        )

        return results

    def _compute_final_score(
        self,
        bm25_score: float,
        confidence: float,
        created_at: str,
    ) -> float:
        """Combined score: BM25 × time_decay + confidence weight.

        ``bm25_score`` is negative for relevant docs (SQLite FTS5 convention).
        The caller negates it (``-bm25_score``) before storing in the result
        dict, so here we treat it as positive relevance magnitude.
        """
        score = bm25_score

        try:
            dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            age_days = (datetime.now(UTC) - dt).days
            time_decay = 1.0 if age_days < 30 else math.exp(-0.01 * (age_days - 30))
            score *= time_decay
        except (AttributeError, ValueError, TypeError):
            time_decay = -1.0  # sentinel for "unparseable" → skipped decay
            age_days = -1

        try:
            normalized_confidence = float(confidence)
            if not math.isfinite(normalized_confidence):
                raise ValueError
        except (TypeError, ValueError):
            normalized_confidence = 0.5
        score += normalized_confidence * _CONFIDENCE_WEIGHT

        logger.debug(
            "_compute_final_score: bm25_in=%.4f time_decay=%s age_days=%s conf=%.2f -> final=%.4f",
            bm25_score,
            time_decay,
            age_days,
            normalized_confidence,
            score,
        )
        return score

    # ── Stats ──────────────────────────────────────────────────────────

    def stats(self) -> dict[str, Any]:
        """Index statistics."""
        with self._lock:
            conn = self._conn
            total = conn.execute("SELECT COUNT(*) FROM memory_fts").fetchone()[0]
        return {
            "total_docs": total,
            "jieba": _jieba_available,
            "db_path": self._db_path,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _scope_value(value: str | None) -> str:
    """Encode a typed scope value so ``None`` cannot collide with a user id."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _scope_key(scope: dict[str, str | None]) -> tuple[str, str]:
    user_id = scope.get("userId")
    agent_name = scope.get("agentName")
    if user_id is not None and not isinstance(user_id, str):
        raise ValueError("retrieval scope userId must be a string or null")
    if agent_name is not None and not isinstance(agent_name, str):
        raise ValueError("retrieval scope agentName must be a string or null")
    return _scope_value(user_id), _scope_value(agent_name)


class FTS5RetrievalAdapter:
    """Scope-aware ``RetrievalPort`` adapter backed by one SQLite FTS5 DB.

    The index is derived data. Canonical facts remain in Markdown and storage
    notifications update only the addressed row. A deterministic composite
    document id prevents equal fact ids in two user/agent scopes from
    overwriting each other.
    """

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._engine = FTS5Retrieval(db_path)

    @staticmethod
    def _document_id(fact_id: str, scope: dict[str, str | None]) -> str:
        scope_user, scope_agent = _scope_key(scope)
        return json.dumps([scope_user, scope_agent, fact_id], ensure_ascii=False, separators=(",", ":"))

    def _document(self, fact: dict[str, Any], scope: dict[str, str | None]) -> dict[str, Any]:
        fact_id = fact.get("id")
        content = fact.get("content")
        if not isinstance(fact_id, str) or not fact_id:
            raise ValueError("retrieval fact.id must be a non-empty string")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("retrieval fact.content must be a non-empty string")
        scope_user, scope_agent = _scope_key(scope)
        payload = dict(fact)
        payload["scope"] = {"userId": scope.get("userId"), "agentName": scope.get("agentName")}
        source = payload.get("source")
        confidence = payload.get("confidence")
        return {
            "fact_id": self._document_id(fact_id, scope),
            "content": content,
            "category": str(payload.get("category") or "context"),
            # 0.0 is a persisted confidence storage._normalize_fact accepts; only unset/null defaults.
            "confidence": 0.5 if confidence is None else float(confidence),
            "created_at": payload.get("createdAt") if isinstance(payload.get("createdAt"), str) else None,
            "scope_user": scope_user,
            "scope_agent": scope_agent,
            "source": source if isinstance(source, str) else json.dumps(source, ensure_ascii=False, default=str),
            "fact_data": payload,
        }

    def upsert(self, fact: dict[str, Any], *, scope: dict[str, str | None], path: str) -> None:
        del path  # Canonical location belongs to storage; the index is rebuildable.
        document = self._document(fact, scope)
        self._engine.index_fact(**document)

    def rebuild(self, records: list[tuple[dict[str, Any], dict[str, str | None], str]], *, scopes: list[dict[str, str | None]] | None) -> None:
        """Atomically replace the records selected by a storage rebuild."""
        documents = [self._document(fact, scope) for fact, scope, _path in records]
        encoded_scopes = None
        if scopes is not None:
            encoded_scopes = [_scope_key(scope) for scope in scopes]
        self._engine.replace_documents(documents, scopes=encoded_scopes)

    def remove(self, fact_id: str, *, scope: dict[str, str | None]) -> None:
        self._engine.remove_fact(self._document_id(fact_id, scope))

    def search(
        self,
        query: str,
        *,
        scopes: list[dict[str, str | None]],
        top_k: int,
        mode: str,
        filters: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """Search the derived index for facts visible in ``scopes``.

        Returns ``[]`` only for a genuine miss or an empty/invalid request.

        Raises:
            sqlite3.DatabaseError: the index cannot answer (locked, corrupt,
                or schema drift); a locked or drifted index raises the
                ``sqlite3.OperationalError`` subtype, corruption raises the
                broader base class. Callers must not present that as
                "no memory"; DeerMem logs it and falls back to canonical
                Markdown facts.
        """
        if not query.strip() or top_k <= 0:
            return []
        if mode not in {"hybrid", "fts5", "lexical"}:
            raise ValueError(f"unsupported FTS5 retrieval mode: {mode}")

        filters = filters or {}
        category = filters.get("category")
        if category is not None and not isinstance(category, str):
            raise ValueError("retrieval category filter must be a string")

        results: list[dict[str, Any]] = []
        per_scope_limit = top_k * 4
        for scope in scopes:
            scope_user, scope_agent = _scope_key(scope)
            for candidate in self._engine.search(
                query,
                scope_user=scope_user,
                scope_agent=scope_agent,
                category=category,
                top_k=per_scope_limit,
            ):
                fact = dict(candidate)
                score = float(fact.pop("score", 0.0))
                bm25_score = float(fact.pop("bm25_score", 0.0))
                if any(fact.get(key) != value for key, value in filters.items()):
                    continue
                results.append(
                    {
                        "fact": fact,
                        "score": score,
                        "matchType": "fts5",
                        "retrieval": {"bm25": bm25_score},
                    }
                )

        results.sort(key=lambda result: result["score"], reverse=True)
        return results[:top_k]

    def clear(self, *, scopes: list[dict[str, str | None]] | None = None) -> None:
        if scopes is None:
            self._engine.clear_index()
            return
        for scope in scopes:
            scope_user, scope_agent = _scope_key(scope)
            self._engine.clear_scope(scope_user=scope_user, scope_agent=scope_agent)

    def stats(self) -> dict[str, Any]:
        return self._engine.stats()

    def close(self) -> None:
        self._engine.close()


def create_fts5_retrieval(config: Any) -> FTS5RetrievalAdapter | None:
    """Build DeerMem's bundled adapter, using a persistent derived index.

    Standalone ``DeerMem`` instances with no configured storage root use an
    in-memory index. The host factory always injects an absolute storage root,
    so normal Gateway instances persist the rebuildable index below it, or at
    ``retrieval_index_path`` when the operator keeps it off a shared volume.
    Corruption recovery below deletes only that index's own files.
    """
    index_dir = retrieval_index_directory(getattr(config, "storage_path", ""), getattr(config, "retrieval_index_path", ""))
    if index_dir is None:
        db_path: str | Path = ":memory:"
    else:
        index_dir.mkdir(parents=True, exist_ok=True)
        db_path = index_dir / "memory-fts5.sqlite3"
    try:
        return FTS5RetrievalAdapter(db_path)
    except sqlite3.DatabaseError as exc:
        # Busy/locked, permissions, I/O and unavailable FTS5 are not evidence
        # of corruption. Extended SQLite codes retain the primary low byte.
        error_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if db_path == ":memory:" or error_code not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
            logger.warning("SQLite FTS5 is unavailable; DeerMem will use substring retrieval: %s", exc)
            return None

        logger.warning("Derived memory retrieval index is invalid; recreating it: %s", exc)
        try:
            for path in (Path(db_path), Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
                path.unlink(missing_ok=True)
            return FTS5RetrievalAdapter(db_path)
        except (OSError, sqlite3.DatabaseError) as retry_exc:
            logger.warning(
                "SQLite FTS5 index recreation failed; DeerMem will use substring retrieval: %s",
                retry_exc,
            )
            return None
