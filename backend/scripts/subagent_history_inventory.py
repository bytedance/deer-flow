"""Inspect ordinary task() checkpoint histories in one file-backed SQLite thread."""

import argparse
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from uuid import UUID

# Both aggregates belong to the same SELECT, so a WAL commit cannot split the
# snapshot. Group each table independently: joining individual writes to
# checkpoints would multiply counts and omit namespaces with writes alone.
# Keep every execution claim, including duplicates, without multiplying rows.
# Hex keeps malformed UTF-8 out of the JSON aggregate.
# X'' marks an ambiguous or invalid parent, distinct from a missing/null one.
_INVENTORY = """
    WITH scoped AS (
        SELECT checkpoint_ns,
               CASE WHEN json_valid(CAST(metadata AS TEXT)) AND df_valid_metadata(CAST(metadata AS BLOB))
                    THEN CAST(metadata AS TEXT) END AS meta
        FROM checkpoints
        WHERE thread_id = :thread AND checkpoint_ns GLOB :pattern
    )
    SELECT checkpoint_ns,
           (SELECT json_group_array(CASE WHEN type = 'text' THEN hex(atom) END)
            FROM json_each(meta) WHERE key = 'deerflow_subagent_execution_id') AS execution_claims,
           (SELECT CASE WHEN count(*) > 1 THEN X''
                        WHEN max(type) = 'text' THEN max(CAST(atom AS BLOB))
                        WHEN max(type) != 'null' THEN X'' END
            FROM json_each(meta) WHERE key = 'deerflow_parent_run_id') AS parent_run_id,
           count(*) AS checkpoint_rows, 0 AS write_rows
    FROM scoped
    GROUP BY checkpoint_ns, execution_claims, parent_run_id
    UNION ALL
    SELECT checkpoint_ns, NULL, NULL, 0, count(*)
    FROM writes
    WHERE thread_id = :thread AND checkpoint_ns GLOB :pattern
    GROUP BY checkpoint_ns
    ORDER BY checkpoint_ns
"""

_CHILD_PREFIX = "deerflow_subagent:"

# Keep this a standalone stdlib-only script. Pin the sorted (name, table,
# SQL) triples of subagent_closure._GUARDS, including whitespace, for v1.
_GUARD_DIGEST = "76b93ebba62756d1b9fdf7d5b127ecf8e4d142a764478df2d8332600a57f02ec"
_WRITERS = "subagent_checkpoint_writers"
_COLUMNS = {
    _WRITERS: {"thread_id", "checkpoint_ns", "thread_incarnation", "execution_id", "parent_run_id", "protocol_version", "write_revision", "closure_seq", "closed_at_ms"},
    "threads_meta": {"thread_id", "incarnation"},
    "checkpoints": {"checkpoint_id"},
    "writes": {"checkpoint_id"},
}
_PROOFS = """
    SELECT w.checkpoint_ns, w.execution_id, w.parent_run_id, w.protocol_version,
           w.write_revision, w.closure_seq, w.closed_at_ms,
           (w.thread_incarnation != '' AND w.thread_incarnation = t.incarnation) AS current_thread,
           EXISTS (
               SELECT 1 FROM writes AS a
               WHERE a.thread_id = w.thread_id AND a.checkpoint_ns = w.checkpoint_ns
                 AND NOT EXISTS (SELECT 1 FROM checkpoints AS c
                                 WHERE c.thread_id = a.thread_id AND c.checkpoint_ns = a.checkpoint_ns
                                   AND c.checkpoint_id = a.checkpoint_id)
           ) AS orphan
    FROM subagent_checkpoint_writers AS w
    LEFT JOIN threads_meta AS t ON t.thread_id = w.thread_id
    WHERE w.thread_id = ?
"""


def _read_proofs(db: sqlite3.Connection, thread_id: str) -> tuple[dict, str | None]:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    if _WRITERS not in tables:
        return {}, None
    for table, required in _COLUMNS.items():
        if table not in tables or not required.issubset(row["name"] for row in db.execute(f"PRAGMA table_info({table})")):
            return {}, "Incompatible checkpoint closure schema."
    guards = [tuple(row) for row in db.execute("SELECT name, tbl_name, sql FROM sqlite_schema WHERE type = 'trigger' AND name GLOB 'df_dcr_v1_*' ORDER BY name")]
    if hashlib.sha256(json.dumps(guards, separators=(",", ":")).encode("utf-8")).hexdigest() != _GUARD_DIGEST:
        return {}, "Missing or incompatible checkpoint write guards."
    return {row["checkpoint_ns"]: row for row in db.execute(_PROOFS, (thread_id,))}, None


def _verify(history: dict, proof: sqlite3.Row) -> str | None:
    """Return the reason a proof cannot be trusted, or None for a verified closure."""
    if not proof["current_thread"]:
        return "The writer does not belong to the current thread incarnation."
    if proof["closure_seq"] is None:
        return "The registered writer has no committed closure."
    try:
        canonical = str(UUID(history["execution_id"]))
    except ValueError:
        return "Invalid execution ID."
    if proof["execution_id"] != canonical or canonical != history["execution_id"] or proof["parent_run_id"] != history["parent_run_id"]:
        return "Writer identity disagrees with the checkpoint metadata."
    if proof["protocol_version"] != 1 or any(type(proof[key]) is not int or proof[key] <= 0 for key in ("closure_seq", "closed_at_ms", "write_revision")):
        return "Unsupported or incomplete checkpoint closure record."
    # Ignored or replaced items also increment the revision, so it can exceed
    # the surviving logical row count. It can never be smaller.
    if proof["orphan"] or proof["write_revision"] < history["checkpoint_rows"] + history["write_rows"]:
        return "Checkpoint rows are inconsistent with the closure record."
    return None


def _valid_metadata(raw: bytes | None) -> bool:
    # SQLite's json_valid can stop at a raw NUL and accept invalid UTF-8.
    # Parse the complete bytes, leaving duplicate identity keys to json_each.
    if raw is None:
        return False
    try:
        return isinstance(json.loads(raw.decode("utf-8")), dict)
    except (ValueError, RecursionError):
        return False


def _decode_id(value: bytes | None) -> str | None:
    # SQLite JSON strings can contain invalid UTF-8, including lone surrogates.
    try:
        return value.decode("utf-8") if value is not None else None
    except UnicodeDecodeError:
        return None


def inspect_thread(db_path: Path, thread_id: str) -> list[dict]:
    """Return logical row counts for exact child namespaces, without loading payloads."""
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.create_function("df_valid_metadata", 1, _valid_metadata, deterministic=True)
        db.row_factory = sqlite3.Row
        # Preserve malformed TEXT as distinct, unmatchable code points. A
        # corrupt writer ID must not prevent inspection of its siblings.
        db.text_factory = lambda raw: raw.decode("utf-8", errors="surrogateescape")
        # Include schema, guards, current incarnation and proof in the same
        # WAL read snapshot as the independent history aggregates.
        db.execute("BEGIN")
        rows = db.execute(_INVENTORY, {"thread": thread_id, "pattern": f"?*|{_CHILD_PREFIX}?*"}).fetchall()
        proofs, incompatible = _read_proofs(db, thread_id)

    histories = []
    addresses = Counter()
    for namespace, group in groupby(rows, key=itemgetter("checkpoint_ns")):
        # LangGraph appends a numeric subgraph counter for repeated graph
        # calls in a parent node. Keep it in the reported namespace.
        parent, _, tail = namespace.rpartition(f"|{_CHILD_PREFIX}")
        namespace_id, separator, counter = tail.partition("|")
        if not namespace_id or (separator and not (counter.isascii() and counter.isdecimal())):
            continue
        counts = list(group)
        checkpoints = [row for row in counts if row["checkpoint_rows"]]
        execution_ids = set()
        for row in checkpoints:
            claims = json.loads(row["execution_claims"])
            if len(claims) != 1:
                # Missing or repeated keys cannot establish identity, even
                # when every copy happens to have the same value.
                execution_ids.add(None)
            execution_ids.update(_decode_id(bytes.fromhex(claim)) if claim is not None else None for claim in claims)
        # A conflicting namespace can still claim an execution in its
        # metadata. Do not certify either side of such an ambiguity.
        addresses.update(execution_ids | {namespace_id})
        parent_ids = {_decode_id(row["parent_run_id"]) for row in checkpoints if row["parent_run_id"]}
        matches = execution_ids == {namespace_id}
        reason = "No durable record confirms the checkpoint writer has finished."
        if not matches:
            reason = "Checkpoint metadata is missing or disagrees with the execution namespace."
        elif len(parent_ids) > 1:
            reason = "Checkpoint metadata records conflicting parent run IDs."
        elif incompatible:
            reason = incompatible
        elif namespace in proofs:
            parents = {row["parent_run_id"] for row in checkpoints}
            if len(parents) != 1 or any(value is not None and not _decode_id(value) for value in parents):
                reason = "Checkpoint metadata has missing or invalid parent run IDs."
            elif f"|{_CHILD_PREFIX}" in parent:
                reason = "Nested subagent histories have no supported closure protocol."
            else:
                reason = None
        histories.append(
            {
                "checkpoint_ns": namespace,
                "execution_id": namespace_id if matches else None,
                "parent_run_id": next(iter(parent_ids)) if matches and len(parent_ids) == 1 else None,
                "checkpoint_rows": sum(row["checkpoint_rows"] for row in checkpoints),
                "write_rows": sum(row["write_rows"] for row in counts),
                "status": "unknown / retained",
                "reason": reason,
            }
        )
    for history in histories:
        if history["reason"] is not None:
            continue
        proof = proofs[history["checkpoint_ns"]]
        if addresses[history["execution_id"]] != 1:
            history["reason"] = "Multiple checkpoint namespaces identify the same execution."
        elif reason := _verify(history, proof):
            history["reason"] = reason
        else:
            history.update(
                status="closed / retained",
                reason="A committed closure record and database guards confirm this writer has finished.",
                closure_seq=proof["closure_seq"],
                closed_at_ms=proof["closed_at_ms"],
            )
    return histories


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="path to the SQLite checkpoint database")
    parser.add_argument("--thread-id", required=True, help="parent thread to inspect")
    args = parser.parse_args()
    try:
        histories = inspect_thread(args.db, args.thread_id)
    except (OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Could not inspect {args.db}: {exc}\n")
    print(json.dumps({"thread_id": args.thread_id, "histories": histories}, indent=2))


if __name__ == "__main__":
    main()
