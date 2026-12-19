"""Measured operation evidence, independent of checkpoint save intervals."""

import asyncio
import json
import logging
import math
import sqlite3
from collections import defaultdict, deque
from contextlib import closing
from pathlib import Path
from threading import Condition, Lock, Thread

KEY = "deerflow_trajectory_timing"
MAX_PENDING_TIMINGS = 1024
TIMING_DRAIN_SECONDS = 5
TIMING_SCHEMA_VERSION = 1
OUTCOMES = {"completed", "failed", "timeout", "cancelled", "interrupted"}
logger = logging.getLogger(__name__)


def finite_ms(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 <= value <= 365 * 86400000
        and math.isfinite(value)
    )


class TimingOptions:
    def __init__(self, config=None):
        config = dict(config or {})
        self.enabled = config.get("enabled", True)
        if not isinstance(self.enabled, bool):
            raise ValueError("timing.enabled must be a boolean")
        self.thresholds = dict(config.get("slow_thresholds_ms") or {})
        for key, value in self.thresholds.items():
            if not isinstance(key, str) or not (
                key in {"model", "tool"}
                or (key.startswith(("model:", "tool:")) and key.split(":", 1)[1])
            ):
                raise ValueError(
                    "Slow thresholds use model, tool, model:<name>, tool:<name>"
                )
            if value is not None and (not finite_ms(value) or value == 0):
                raise ValueError(
                    "Slow thresholds must be positive milliseconds or null"
                )

    def project(self, value):
        if not isinstance(value, dict) or not finite_ms(value.get("duration_ms")):
            return None
        if not isinstance(value.get("operation"), str) or value["operation"] not in {
            "tool",
            "model",
        }:
            return None
        if (
            not isinstance(value.get("outcome"), str)
            or value["outcome"] not in OUTCOMES
        ):
            return None
        result = {
            key: value.get(key)
            for key in (
                "span_id",
                "operation",
                "name",
                "duration_ms",
                "outcome",
                "started_at",
                "ended_at",
                "error_type",
                "measurement",
            )
        }
        specific = f"{result['operation']}:{result['name']}"
        key = specific if specific in self.thresholds else result["operation"]
        threshold = self.thresholds.get(key)
        result["slow_threshold_key"] = key if key in self.thresholds else None
        result["slow_threshold_ms"] = threshold
        result["is_slow"] = threshold is not None and result["duration_ms"] >= threshold
        return result


class TimingRepository:
    """Gateway service that persists timing records off the agent call path."""

    def __init__(self, path=None, options=None):
        self.path = path
        self.options = options or TimingOptions()
        self._condition = Condition()
        self._pending = deque()
        self._dropped = 0
        self._accepting = False
        self._worker = None
        self._schema_lock = Lock()
        self._schema_path = None

    async def start(self, deps):
        with self._condition:
            if self._worker is not None and self._worker.is_alive():
                if not self._accepting:
                    raise RuntimeError(
                        "Previous trajectory timing writer is still stopping"
                    )
                return
            self._worker = Thread(
                target=self._write_pending, name="trajectory-timing", daemon=True
            )
            self._worker.start()
            self._accepting = True

    async def stop(self):
        with self._condition:
            self._accepting = False
            worker = self._worker
            self._condition.notify_all()
        if worker is None:
            return
        try:
            await asyncio.to_thread(worker.join, TIMING_DRAIN_SECONDS)
        finally:
            with self._condition:
                unwritten = len(self._pending)
                self._pending.clear()
            if unwritten:
                logger.warning(
                    "Dropped %d pending trajectory timings on shutdown", unwritten
                )

    def enqueue(self, record):
        """Accept work from sync or async middleware without doing file I/O."""
        with self._condition:
            if not self._accepting:
                return False
            if len(self._pending) >= MAX_PENDING_TIMINGS:
                self._dropped += 1
                return False
            self._pending.append(record)
            self._condition.notify()
        return True

    def _write_pending(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending or not self._accepting)
                if not self._pending:
                    return
                record = self._pending.popleft()
                dropped = self._dropped
                self._dropped = 0
            if dropped:
                logger.warning(
                    "Trajectory timing queue full; dropped %d timings", dropped
                )
            try:
                self.append(record)
            except (OSError, sqlite3.Error, ValueError):
                logger.warning("Could not persist trajectory timing", exc_info=True)

    def _path(self):
        if self.path is not None:
            return Path(self.path).resolve()
        from .gateway import timing_path

        return timing_path()

    def _ensure_schema(self, path):
        with self._schema_lock:
            if self._schema_path == path:
                return
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with closing(sqlite3.connect(path, timeout=2)) as conn:
                path.chmod(0o600)
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    # Check again under the writer lock in case another Gateway
                    # has initialized this database since the first read.
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        version = conn.execute("PRAGMA user_version").fetchone()[0]
                        if version == 0:
                            conn.execute(
                                "CREATE TABLE IF NOT EXISTS timings ("
                                "span_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, thread_id TEXT NOT NULL, "
                                "execution_id TEXT, message_id TEXT, anchor_id TEXT, parent_checkpoint_id TEXT, data TEXT NOT NULL)"
                            )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS timing_scope ON timings(user_id,thread_id,execution_id)"
                            )
                            for field in (
                                "message_id",
                                "anchor_id",
                                "parent_checkpoint_id",
                            ):
                                conn.execute(
                                    f"CREATE INDEX IF NOT EXISTS timing_{field} ON timings(user_id,thread_id,execution_id,{field})"
                                )
                            conn.execute(f"PRAGMA user_version={TIMING_SCHEMA_VERSION}")
                            version = TIMING_SCHEMA_VERSION
                if version != TIMING_SCHEMA_VERSION:
                    raise sqlite3.DatabaseError(
                        "Unsupported trajectory timing database schema"
                    )
            self._schema_path = path

    def append(self, record):
        path = self._path()
        self._ensure_schema(path)
        # Records contain identities and timings, never prompts or tool arguments.
        with closing(sqlite3.connect(path, timeout=2)) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO timings VALUES(?,?,?,?,?,?,?,?)",
                (
                    record["span_id"],
                    record["user_id"],
                    record["thread_id"],
                    record.get("execution_id"),
                    record.get("message_id"),
                    record.get("anchor_id"),
                    record.get("parent_checkpoint_id"),
                    json.dumps(record, allow_nan=False),
                ),
            )

    def _find(self, user, thread, execution, ids, checkpoint_ids=None):
        path = self._path()
        if not path.exists() or (not ids and not checkpoint_ids):
            return []
        ids = ids or [""]
        matches = ",".join("?" for _ in ids)
        anchors = f"anchor_id IN ({matches})"
        params = [user, thread, execution, *ids]
        if checkpoint_ids is not None:
            checkpoints = checkpoint_ids or [""]
            placeholders = ",".join("?" for _ in checkpoints)
            anchors = f"parent_checkpoint_id IN ({placeholders}) OR (parent_checkpoint_id IS NULL AND {anchors})"
            params.extend(checkpoints)
        params.extend(ids)
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as conn:
            rows = conn.execute(
                "SELECT data FROM timings WHERE user_id=? AND thread_id=? AND "
                f"execution_id IS ? AND (message_id IN ({matches}) OR {anchors}) "
                "ORDER BY rowid DESC LIMIT 2001",
                params,
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    async def enrich(
        self, rows, user, thread, execution=None, checkpoint_ids=None, *, options=None
    ):
        policy = options or self.options
        ids = list(dict.fromkeys(row.get("id") for row in rows if row.get("id")))
        warnings = []
        try:
            records = await asyncio.to_thread(
                self._find, user, thread, execution, ids, checkpoint_ids
            )
        except (OSError, sqlite3.Error, ValueError):
            logger.warning(
                "Trajectory timing evidence could not be read", exc_info=True
            )
            records = []
            warnings.append("计时证据读取失败，部分耗时可能未记录。")
        if len(records) > 2000:
            warnings.append("关联计时记录较多，仅读取最近 2000 项。")
            records = records[:2000]
        by_message = {}
        for record in records:
            if record.get("message_id"):
                by_message.setdefault(record["message_id"], record)

        by_checkpoint, by_anchor = defaultdict(list), defaultdict(list)
        for record in reversed(records):
            if record.get("has_output", bool(record.get("message_id"))):
                continue
            timing = policy.project(record)
            if timing is None or timing["outcome"] == "completed":
                continue
            checkpoint = record.get("parent_checkpoint_id")
            anchor = record.get("anchor_id")
            row_id = "timing:" + record["span_id"]
            operation = "模型响应" if timing["operation"] == "model" else "工具调用"
            failure = {
                "row_id": row_id,
                "id": row_id,
                "kind": "timing",
                "text": f"{operation}未留下完整输出；此项来自实际调用边界的计时记录。",
                "tool_name": record["name"] if timing["operation"] == "tool" else None,
                "created_at": record["ended_at"],
                "timing": timing,
                "checkpoint_id": checkpoint,
                "source": "runtime_timing",
                "anchor_message_id": anchor,
                "tool_calls": [],
                "truncated": False,
            }
            if checkpoint and checkpoint_ids is not None:
                by_checkpoint[checkpoint].append(failure)
            elif anchor:
                by_anchor[anchor].append(failure)

        rows_with_anchors = []
        for row in rows:
            evidence = by_message.get(row.get("id"), row.get("timing"))
            if row["kind"] in {"assistant", "tool", "timing"}:
                timing = policy.project(evidence)
                if (
                    timing
                    and row.get("model_error_fallback")
                    and timing["outcome"] == "completed"
                ):
                    timing["outcome"] = "failed"
                row["timing"] = timing
            rows_with_anchors.append(row)
            for failure in by_anchor.pop(row.get("id"), []):
                if not failure["checkpoint_id"]:
                    failure["checkpoint_id"] = row.get("checkpoint_id")
                rows_with_anchors.append(failure)

        if not by_checkpoint:
            return rows_with_anchors, warnings
        rows_by_checkpoint = defaultdict(list)
        for row in rows_with_anchors:
            rows_by_checkpoint[row["checkpoint_id"]].append(row)
        ordered = []
        for checkpoint in checkpoint_ids:
            ordered.extend(rows_by_checkpoint[checkpoint])
            ordered.extend(by_checkpoint[checkpoint])
        return ordered, warnings
