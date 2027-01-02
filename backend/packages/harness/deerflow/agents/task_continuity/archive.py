"""Immutable, checkpoint-reachable source batches in a thread-local SQLite file.

Only visible text and tool-call arguments enter the archive. Message envelopes,
reasoning, artifacts and binary blocks are deliberately not serialized.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
from threading import Lock

import regex
from deerflow_extension_api import ContentKind, read_provenance
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.config import get_config

from deerflow.agents.human_input import read_human_input_response
from deerflow.agents.task_continuity.state import normalize_task_history
from deerflow.config.paths import get_paths
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.utils.file_io import run_file_io
from deerflow.utils.messages import message_content_to_text

logger = logging.getLogger(__name__)

_SOURCE_LOOKUP_CACHE_BATCHES = 128
_COLD_LOOKUP_ROWID_WINDOW = 16
_source_lookup_cache: OrderedDict[tuple[Path, str, int], dict[str, int]] = OrderedDict()
_source_lookup_lock = Lock()


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def scope(runtime) -> tuple[Path, str]:
    context = getattr(runtime, "context", None) or {}
    thread_id = context.get("thread_id")
    if not thread_id:
        config = getattr(runtime, "config", None)
        if config is None:
            try:
                config = get_config()
            except RuntimeError:
                config = {}
        thread_id = config.get("configurable", {}).get("thread_id")
    if not isinstance(thread_id, str) or not thread_id:
        raise ValueError("Task history requires a thread ID")
    user_id = resolve_runtime_user_id(runtime)
    path = get_paths().thread_dir(thread_id, user_id=user_id) / "task-history" / "history.sqlite"
    return path, digest([user_id, thread_id])


def records(messages, cap: int = 16000) -> list[dict]:
    result = []
    for message in messages:
        if not isinstance(message, (HumanMessage, AIMessage, ToolMessage)):
            continue
        # Framework injections are data for the current call, not source history.
        # A skill-file read is a real tool result even though it carries
        # SKILL_BODY provenance for context attribution, so its text stays
        # searchable after it leaves the active list.
        provenance = read_provenance(message)
        skill_read_result = isinstance(message, ToolMessage) and provenance is not None and provenance.content_kind == ContentKind.SKILL_BODY
        hidden_injection = message.additional_kwargs.get("hide_from_ui") and not (isinstance(message, HumanMessage) and read_human_input_response(message.additional_kwargs) is not None)
        if hidden_injection or (not skill_read_result and any(message.additional_kwargs.get(key) for key in ("deerflow_content_kind", "dynamic_context_reminder"))) or (message.name or "").startswith("__"):
            continue
        content = message.content
        # Mixed LangChain content may contain plain strings. Filter typed blocks
        # before normalization so a reasoning/image/unknown block's text field
        # cannot enter the archive through the broader shared text extractor.
        if isinstance(content, list):
            content = [block for block in content if isinstance(block, str) or (isinstance(block, dict) and block.get("type") == "text")]
        text = message_content_to_text(content)
        calls = getattr(message, "tool_calls", None)
        if calls:
            text += "\nTool calls: " + json.dumps([{k: c.get(k) for k in ("name", "args", "id")} for c in calls], ensure_ascii=False, default=str)
        if not text.strip():
            continue
        source = {"role": message.type, "message_id": message.id, "name": message.name, "text": text}
        source_id = "r" + digest(source)[:32]
        result.append({**source, "id": source_id, "text": text[:cap], "truncated": len(text) > cap})
    return result


# Use the Unicode script property to cover Han characters outside ideograph blocks.
_SINGLE_HAN_CHAR = regex.compile(r"\p{Script=Han}")


def _token_spans(folded: str):
    """Preserve indexed token positions in casefolded text without changing tokenization."""
    for match in re.finditer(r"[^\W_]+", folded):
        word = match.group()
        if re.search(r"[\u3400-\u9fff]", word):
            for index in range(max(1, len(word) - 1)):
                yield word[index : index + 2], match.start() + index, match.start() + min(index + 2, len(word))
        else:
            yield word, match.start(), match.end()


def _tokens(text: str) -> list[str]:
    return list(dict.fromkeys(word for word, _, _ in _token_spans(text.casefold())))


def terms(text: str) -> list[str]:
    return _tokens(text[:500])[:32]


def index_text(text: str) -> str:
    return " ".join(_tokens(text))


def _search_excerpt(text: str, keywords: list[str], *, substring: bool) -> dict:
    """Locate the first fitting casefolded keyword match in the readable source."""
    folded = text.casefold()
    if substring:
        hits = [(position, position + len(term)) for term in keywords if (position := folded.find(term)) >= 0]
    else:
        keyword_set = set(keywords)
        hits = [(left, right) for word, left, right in _token_spans(folded) if word in keyword_set]
    start = 0
    if hits:
        positions = [index for index, char in enumerate(text) for _ in char.casefold()]
        fitting_hits = []
        for left, right in hits:
            term = folded[left:right]
            while left >= 0:
                match_start, match_end = positions[left], positions[right - 1] + 1
                if match_end - match_start <= 600:
                    fitting_hits.append((match_start, match_end))
                    break
                if not substring:
                    break
                # A later occurrence can have a shorter original span even
                # though it casefolds to the same term. Preserve overlaps.
                left = folded.find(term, left + 1)
                right = left + len(term)
        hits = fitting_hits
    if hits:
        match_start, match_end = min(hits)
        start = max(0, min(match_start - (600 - (match_end - match_start)) // 2, len(text) - 600))
    end = min(len(text), start + 600)
    return {"excerpt": text[start:end], "excerpt_start": start, "excerpt_end": end, "excerpt_match": bool(hits)}


def reachable(state: dict, owner: str) -> list[str]:
    history = normalize_task_history(state.get("task_history"))
    if history.get("scope") != owner:
        return []
    return history.get("batches", [])


def capture(state: dict, runtime, messages, config) -> dict:
    """Publish a batch only via the returned checkpoint update; rollback stays isolated."""
    history = normalize_task_history(state.get("task_history"))
    try:
        path, owner = scope(runtime)
        sources = records(messages, config.max_record_chars)
        if not sources:
            # An empty capture has nothing to retain and must not displace sources.
            return history
        old = reachable(state, owner)
        omitted = max(0, len(sources) - config.max_records_per_batch)
        sources = sources[-config.max_records_per_batch :]
        batch = digest([owner, sources])
        batches = [*[previous for previous in old if previous != batch], batch][-config.max_batches :]
        placeholders = ",".join("?" for _ in batches)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.execute("PRAGMA max_page_count=32768")  # 128 MiB at SQLite's default page size.
            db.execute("CREATE TABLE IF NOT EXISTS batches (id TEXT PRIMARY KEY, created INTEGER)")
            db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS sources USING fts5(batch UNINDEXED, id UNINDEXED, payload UNINDEXED, words)")
            # Lock before selecting victims, so concurrent captures cannot plan
            # against stale retention state. Rollback restores evicted rows if
            # the replacement still cannot fit within SQLite's page ceiling.
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute("SELECT 1 FROM batches WHERE id=?", (batch,)).fetchone()
            created = db.execute("SELECT COALESCE(MAX(created) + 1, 1) FROM batches").fetchone()[0]
            # Retain the batches referenced by the next checkpoint first. An
            # earlier capture may have finished writing without publishing its checkpoint.
            expired = db.execute(
                f"SELECT id FROM batches WHERE id != ? ORDER BY (id IN ({placeholders})) DESC, created DESC LIMIT -1 OFFSET ?",
                [batch, *batches, config.max_batches - 1],
            ).fetchall()
            for (expired_id,) in expired:
                db.execute("DELETE FROM sources WHERE batch=?", (expired_id,))
                db.execute("DELETE FROM batches WHERE id=?", (expired_id,))
            if not exists:
                db.execute("INSERT INTO batches VALUES (?, ?)", (batch, created))
                db.executemany("INSERT INTO sources VALUES (?, ?, ?, ?)", [(batch, r["id"], json.dumps(r, ensure_ascii=False), index_text(r["text"])) for r in sources])
        return {"scope": owner, "batches": batches, "omitted_records": omitted, "status": "available"}
    except (OSError, sqlite3.Error, ValueError):
        logger.warning("Task history capture unavailable; preserving ordinary compaction", exc_info=False)
        return {**history, "status": "unavailable"}


async def acapture(*args) -> dict:
    # Drain a started filesystem write before cancellation can release thread resources.
    task = asyncio.create_task(run_file_io(capture, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        raise


def _cached_source_locators(path: Path, batch_versions: list[tuple[str, int]]) -> dict[str, dict[str, int]]:
    locators: dict[str, dict[str, int]] = {}
    with _source_lookup_lock:
        for batch, created in batch_versions:
            key = (path, batch, created)
            if key in _source_lookup_cache:
                locators[batch] = _source_lookup_cache[key]
                _source_lookup_cache.move_to_end(key)
    return locators


def _fill_source_locators(db: sqlite3.Connection, path: Path, batch_versions: list[tuple[str, int]], locators: dict[str, dict[str, int]]) -> None:
    missing = {batch: {} for batch, _ in batch_versions if batch not in locators}
    placeholders = ",".join("?" for _ in missing)
    for rowid, batch, source_id in db.execute(f"SELECT rowid, batch, id FROM sources WHERE batch IN ({placeholders}) ORDER BY rowid", tuple(missing)):
        missing[batch].setdefault(source_id, rowid)

    # A native batch ID hashes its ordered records. The creation sequence
    # distinguishes an evicted batch from a later insertion of those records.
    with _source_lookup_lock:
        for batch, created in batch_versions:
            if batch in missing:
                key = (path, batch, created)
                _source_lookup_cache[key] = missing[batch]
                _source_lookup_cache.move_to_end(key)
        while len(_source_lookup_cache) > _SOURCE_LOOKUP_CACHE_BATCHES:
            _source_lookup_cache.popitem(last=False)
    locators.update(missing)


def _exact_source_row(db: sqlite3.Connection, path: Path, batches: list[str], placeholders: str, source_id: str) -> tuple[int, tuple[str] | None]:
    db.execute("BEGIN")  # Pin batch versions, locator checks and payload to the same snapshot.
    batch_versions = db.execute(f"SELECT id, created FROM batches WHERE id IN ({placeholders})", batches).fetchall()
    locators = _cached_source_locators(path, batch_versions)
    if len(locators) < len(batch_versions):
        # Checking the oldest rowid range first preserves the first stored
        # version and avoids populating every cold batch for an early hit.
        early_row = db.execute(
            f"SELECT payload FROM sources WHERE rowid <= (SELECT rowid FROM sources ORDER BY rowid LIMIT 1) + ? AND batch IN ({placeholders}) AND id=? ORDER BY rowid LIMIT 1",
            [_COLD_LOOKUP_ROWID_WINDOW - 1, *batches, source_id],
        ).fetchone()
        if early_row is not None:
            return len(batch_versions), early_row
        _fill_source_locators(db, path, batch_versions, locators)
    candidates = sorted((rows[source_id], batch) for batch, rows in locators.items() if source_id in rows)
    if not candidates:
        return len(batch_versions), None

    rowid_placeholders = ",".join("?" for _ in candidates)
    rows = db.execute(
        f"SELECT rowid, batch, payload FROM sources WHERE rowid IN ({rowid_placeholders}) AND id=? ORDER BY rowid",
        [*[rowid for rowid, _ in candidates], source_id],
    ).fetchall()
    # Check every duplicate before choosing the first stored version, since
    # a restored archive may reuse rowids or change their relative order.
    if [(rowid, batch) for rowid, batch, _ in rows] == candidates:
        return len(batch_versions), (rows[0][2],)

    with _source_lookup_lock:
        for batch, created in batch_versions:
            _source_lookup_cache.pop((path, batch, created), None)
    row = db.execute(f"SELECT payload FROM sources WHERE batch IN ({placeholders}) AND id=? ORDER BY rowid LIMIT 1", [*batches, source_id]).fetchone()
    return len(batch_versions), row


def lookup(state: dict, runtime, *, query: str | None = None, source_id: str | None = None, role: str | None = None, excerpts: bool = False, latest_first: bool = False) -> dict:
    path, owner = scope(runtime)
    batches = reachable(state, owner)
    active = records(state.get("messages", []), 64000)
    keywords = terms(query or "")
    if query is not None and not keywords:
        return {"results": [], "status": "empty_query"}
    single_han = len(keywords) == 1 and len(keywords[0]) == 1 and bool(_SINGLE_HAN_CHAR.fullmatch(keywords[0]))
    found = {}
    history = normalize_task_history(state.get("task_history"))
    status = "unavailable" if history.get("status") == "unavailable" else "available"
    active_matches = []
    for row in active:
        if (source_id and row["id"] == source_id) or (query is not None and (role is None or row["role"] == role) and any(t in row["text"].casefold() for t in keywords)):
            active_matches.append(row)
    latest_active = {row["id"]: row for row in reversed(active_matches)} if latest_first else {}
    archive_limit = max(0, 8 - len(latest_active))
    if batches:
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                placeholders = ",".join("?" for _ in batches)
                rows = ()
                if source_id:
                    present, exact_row = _exact_source_row(db, path, batches, placeholders, source_id)
                    rows = (exact_row,) if exact_row is not None else ()
                else:
                    present = db.execute(f"SELECT count(*) FROM batches WHERE id IN ({placeholders})", batches).fetchone()[0]
                if present != len(batches) and status != "unavailable":
                    status = "partially_expired"
                if not source_id and archive_limit:
                    match = keywords[0] if single_han else " OR ".join('"' + term.replace('"', '""') + '"' for term in keywords)
                    # Single Han characters can occur only inside an indexed bigram; keep existing archives searchable.
                    predicate = "instr(words, ?) > 0" if single_han else "sources MATCH ?"
                    role_filter = " AND json_extract(payload, '$.role') = ?" if role is not None else ""
                    parameters = [match, *batches, *([role] if role is not None else [])]
                    # Approximate single-term relevance by indexed document length (terms are deduplicated).
                    order_by = "length(words) - length(replace(words, ' ', '')), rowid" if single_han else "rank"
                    if latest_first:
                        # Recapture moves the checkpoint reference while keeping its stored row IDs.
                        batch_positions = " ".join(f"WHEN ? THEN {position}" for position in range(len(batches)))
                        order_by = f"CASE batch {batch_positions} END DESC, rowid DESC"
                        parameters.extend(batches)
                    # Sort the bounded archive before taking distinct sources.
                    # A SQL row limit can hide distinct sources behind duplicates.
                    rows = db.execute(f"SELECT payload FROM sources WHERE {predicate} AND batch IN ({placeholders}){role_filter} ORDER BY {order_by}", parameters)
                for (payload,) in rows:
                    row = json.loads(payload)
                    if row["id"] in latest_active:
                        continue
                    # Repeated archives share one result slot in either order.
                    found.setdefault(row["id"], row)
                    if len(found) == archive_limit:
                        break
                if excerpts and query is not None and found:
                    # A source may be archived at different lengths; select its first stored version, as history_read does.
                    ids = list(found)
                    id_placeholders = ",".join("?" for _ in ids)
                    canonical = {}
                    for (payload,) in db.execute(f"SELECT payload FROM sources WHERE batch IN ({placeholders}) AND id IN ({id_placeholders}) ORDER BY rowid", [*batches, *ids]):
                        row = json.loads(payload)
                        canonical.setdefault(row["id"], row)
                    found.update(canonical)
        except (OSError, sqlite3.Error):
            status = "unavailable"
    elif history.get("scope") is not None and history["scope"] != owner:
        status = "scope_unavailable"
    archived_matches = list(found.values())
    active_by_id = {row["id"]: row for row in active}
    archived_matches = [active_by_id.get(row["id"], row) for row in archived_matches]
    if latest_first:
        results = [*latest_active.values(), *archived_matches][:8]
    else:
        archived_ids = set(found)
        active_only_by_id = {}
        for row in active_matches:
            if row["id"] not in archived_ids:
                active_only_by_id.setdefault(row["id"], row)
        active_only = list(active_only_by_id.values())
        results = archived_matches[: max(0, 8 - len(active_only))] + active_only[:8]
    if excerpts and query is not None:
        excerpts_result = []
        for row in results:
            # Active text takes precedence when reading by ID, even if only archived FTS matched the source.
            row = dict(active_by_id.get(row["id"], row))
            row.update(_search_excerpt(row.pop("text"), keywords, substring=single_han or row["id"] in active_by_id))
            excerpts_result.append(row)
        results = excerpts_result
    return {"results": results, "status": status}
