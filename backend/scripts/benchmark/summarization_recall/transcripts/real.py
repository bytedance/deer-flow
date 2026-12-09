#!/usr/bin/env python3
"""Rebuild the full, uncompacted message history of one DeerFlow thread.

The database is opened read-only. For a pinned, reproducible fixture, run it
against a copy of the database rather than a live one.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from langchain_core.messages import BaseMessage, HumanMessage, messages_to_dict
from langchain_core.messages.utils import count_tokens_approximately
from langgraph.checkpoint.sqlite import SqliteSaver

from deerflow.agents.middlewares.todo_middleware import TODO_REMINDER_MESSAGE_NAME


def open_saver(db_path: str | Path) -> SqliteSaver:
    """Open the checkpoint database read-only, without ``setup()`` (which writes)."""
    db = Path(db_path).resolve()
    if not db.is_file():
        raise FileNotFoundError(db)
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, check_same_thread=False)
    return SqliteSaver(conn)


def reconstruct_thread(saver: SqliteSaver, thread_id: str, until_checkpoint_id: str | None = None) -> dict:
    """Merge the messages of every root checkpoint of ``thread_id`` into one transcript.

    ``until_checkpoint_id`` stops after that checkpoint, to pin a snapshot.
    Returns the messages plus provenance (checkpoint ids, compactions seen).
    """
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    checkpoints = list(saver.list(config))[::-1]  # list() is newest first
    if not checkpoints:
        raise ValueError(f"no root checkpoints for thread {thread_id}")
    if until_checkpoint_id is not None:
        ids = [c.checkpoint["id"] for c in checkpoints]
        if until_checkpoint_id not in ids:
            raise ValueError(f"checkpoint {until_checkpoint_id} not found in thread {thread_id}")
        checkpoints = checkpoints[: ids.index(until_checkpoint_id) + 1]

    order: list[str] = []
    latest: dict[str, BaseMessage] = {}
    summaries: list[str] = []
    for tup in checkpoints:
        values = tup.checkpoint.get("channel_values", {})
        summary = values.get("summary_text")
        if isinstance(summary, str) and summary and (not summaries or summaries[-1] != summary):
            summaries.append(summary)
        msgs = values.get("messages")
        if msgs is None:
            # A delta-mode checkpoint versions the messages channel but keeps its
            # messages in deltas, not in the values; skipping it would write an
            # empty transcript.
            if "messages" in tup.checkpoint.get("channel_versions", {}):
                raise ValueError(f"checkpoint {tup.checkpoint['id']}: the messages channel is not stored in full; this needs database.checkpoint_channel_mode: full")
            continue
        if not isinstance(msgs, list) or not all(isinstance(m, BaseMessage) for m in msgs):
            raise ValueError(f"checkpoint {tup.checkpoint['id']}: 'messages' is {type(msgs).__name__}, not a message list; this needs database.checkpoint_channel_mode: full")
        for m in msgs:
            if not m.id:
                raise ValueError(f"checkpoint {tup.checkpoint['id']}: message without an id")
            if m.id not in latest:
                order.append(m.id)
            latest[m.id] = m

    merged = [latest[i] for i in order if not (isinstance(latest[i], HumanMessage) and latest[i].name == TODO_REMINDER_MESSAGE_NAME)]
    last = checkpoints[-1]
    return {
        "thread_id": thread_id,
        "checkpoint_count": len(checkpoints),
        "first_checkpoint_id": checkpoints[0].checkpoint["id"],
        "last_checkpoint_id": last.checkpoint["id"],
        "last_step": last.metadata.get("step"),
        "compactions_seen": len(summaries),
        "latest_summary_text": summaries[-1] if summaries else None,
        "live_message_count": len(last.checkpoint.get("channel_values", {}).get("messages") or []),
        "messages": merged,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("db")
    ap.add_argument("thread_id")
    ap.add_argument("out")
    ap.add_argument("--until", help="last checkpoint id to include (pins the snapshot)")
    args = ap.parse_args()

    saver = open_saver(args.db)
    try:
        result = reconstruct_thread(saver, args.thread_id, args.until)
    finally:
        saver.conn.close()
    msgs = result.pop("messages")
    print(f"thread {args.thread_id}: {result['checkpoint_count']} checkpoints, {result['compactions_seen']} compaction(s), live state {result['live_message_count']} msgs")
    print(f"reconstructed: {len(msgs)} msgs (~{count_tokens_approximately(msgs):,} tokens)")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # messages_to_dict output is read back by fixtures.load_transcript.
    out.write_text(json.dumps({**result, "messages": messages_to_dict(msgs)}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
