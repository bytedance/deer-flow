"""Read-only projection of saved state; no model or tool execution."""

import hashlib
import json
import re
from types import SimpleNamespace

from .analysis import PROCESS_KEY, process_evidence
from .timing import KEY, TimingOptions
from .findings import operation_targets, tool_meta_evidence

TEXT_LIMIT = 4000
HIDDEN_CONTROL_NAMES = {
    "summary",
    "loop_warning",
    "todo_reminder",
    "todo_completion_reminder",
}


UPLOAD_TAG = re.compile(r"<(/?)(current_uploads|uploaded_files)>")
UPLOAD_SIZE = re.compile(r"(?:>= )?[0-9]+(?:\.[0-9]+)?[ \t]*[KMGT]?B")
MAX_UPLOAD_BLOCK_CHARS = 256 * 1024
MAX_UPLOAD_ENTRIES = 512


def uploaded_images(text, max_images=16):
    """Project upload references only; bytes remain behind the host's artifact ACL."""
    images = []
    display = []
    opening = None
    copied = scanned = entries = 0

    for tag in UPLOAD_TAG.finditer(text):
        if not tag[1]:
            opening = tag
            continue
        if opening is None or opening[2] != tag[2]:
            continue
        start, end = opening.end(), tag.start()
        block_start = opening.start()
        opening = None
        scanned += end - start
        if scanned > MAX_UPLOAD_BLOCK_CHARS:
            break

        lines = text[start:end].split("\n")
        accepted = 0
        complete = True
        for index, line in enumerate(lines):
            line = line.rstrip(" \t\r")
            if line == "To work with these files:":
                break
            if not line.startswith("- "):
                continue
            entries += 1
            if entries > MAX_UPLOAD_ENTRIES:
                complete = False
                break
            name, delimiter, size = line[2:].rpartition(" (")
            path_line = lines[index + 1].lstrip(" \t") if index + 1 < len(lines) else ""
            if (
                not delimiter
                or not name.strip()
                or not size.endswith(")")
                or not UPLOAD_SIZE.fullmatch(size[:-1])
                or not path_line.startswith("Path:")
            ):
                complete = False
                continue
            path = path_line[len("Path:") :].strip(" \t\r")
            if (
                (max_images is not None and len(images) >= max_images)
                or not path.startswith("/mnt/user-data/uploads/")
                or any(part in {"", ".", ".."} for part in path[1:].split("/"))
                or any(ord(char) < 32 or char == "\\" for char in path)
                or not path.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))
            ):
                complete = False
                continue
            images.append({"name": name.strip(), "path": path, "size": size[:-1]})
            accepted += 1
        if complete and accepted:
            display.append(text[copied:block_start])
            copied = tag.end()
        if entries > MAX_UPLOAD_ENTRIES or (
            max_images is not None and len(images) >= max_images
        ):
            break

    display.append(text[copied:])
    return images, "".join(display).strip()


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


def _visible_content(content):
    """Project text and image blocks without carrying provider metadata."""
    if isinstance(content, str):
        return content
    if not isinstance(content, (list, tuple)):
        return ""
    blocks = []
    for block in content:
        match block:
            case (str() as text) | {"type": "text", "text": str() as text}:
                blocks.append({"type": "text", "text": text})
            case {"type": "image_url", "image_url": {"url": str() as url}}:
                blocks.append({"type": "image_url", "image_url": {"url": url}})
            case {"type": "image_url", "image_url": str() as url}:
                blocks.append({"type": "image_url", "image_url": url})
            case {"type": "image", "url": str() as url}:
                blocks.append({"type": "image", "url": url})
            case {
                "type": "image",
                "base64": str() as data,
                "mime_type": str() as mime,
            } if mime.startswith("image/"):
                blocks.append({"type": "image", "base64": data, "mime_type": mime})
            case {"type": "image", "source": {"type": "url", "url": str() as url}}:
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
            case {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": str() as mime,
                    "data": str() as data,
                },
            } if mime.startswith("image/"):
                blocks.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": mime, "data": data},
                    }
                )
    return blocks


def project(snapshot, text_limit=TEXT_LIMIT, *, include_content=False):
    values = snapshot.values or {}
    messages = []
    for index, raw in enumerate(values.get("messages", ())):
        message = raw.model_dump() if hasattr(raw, "model_dump") else raw
        if not isinstance(message, dict):
            continue
        extra = message.get("additional_kwargs") or {}
        kind = {"human": "user", "ai": "assistant", "tool": "tool"}.get(
            message.get("type", message.get("role"))
        )
        if (
            not kind
            or extra.get("hide_from_ui")
            or message.get("name") in HIDDEN_CONTROL_NAMES
        ):
            continue
        model_error_fallback = (
            kind == "assistant" and extra.get("deerflow_error_fallback") is True
        )
        content = _visible_content(message.get("content", ""))
        text = (
            content
            if isinstance(content, str)
            else "\n".join(
                block["text"] for block in content if block["type"] == "text"
            )
        )
        image_blocks = (
            [block for block in content if block["type"] != "text"]
            if isinstance(content, list)
            else []
        )
        images, display_text = (
            uploaded_images(text, max_images=None if text_limit is None else 16)
            if kind == "user"
            else ([], text)
        )
        calls = []
        truncated = text_limit is not None and len(text) > text_limit
        for call in message.get("tool_calls") or ():
            raw_args = call.get("args")
            name = call.get("name")
            args = json.dumps(raw_args, ensure_ascii=False, default=str)
            truncated |= text_limit is not None and len(args) > text_limit
            projected_call = {
                "id": call.get("id"),
                "name": name,
                "args": args[:text_limit],
                "args_fingerprint": fingerprint(raw_args),
                "operation_targets": operation_targets(name, raw_args),
            }
            if name == "task" and isinstance(raw_args, dict):
                description = raw_args.get("description")
                if isinstance(description, str) and (
                    title := " ".join(description.split())
                ):
                    projected_call["task_description"] = (
                        title if len(title) <= 180 else title[:179] + "…"
                    )
            calls.append(projected_call)
        visible_fingerprint = fingerprint(
            [
                kind,
                text,
                image_blocks,
                message.get("name"),
                message.get("tool_calls"),
                message.get("tool_call_id"),
                message.get("status"),
                extra.get("deerflow_tool_meta"),
                extra.get(PROCESS_KEY),
                model_error_fallback,
            ]
        )
        messages.append(
            {
                "id": message.get("id")
                or f"unidentified:{index}:{visible_fingerprint}",
                "unidentified": not bool(message.get("id")),
                "fingerprint": visible_fingerprint,
                "kind": kind,
                "text": text[:text_limit],
                "display_text": display_text[:text_limit],
                "images": images,
                "tool_calls": calls,
                "tool_name": message.get("name"),
                "tool_call_id": message.get("tool_call_id"),
                "tool_meta": tool_meta_evidence(extra.get("deerflow_tool_meta")),
                "process": process_evidence(extra.get(PROCESS_KEY)),
                "tool_status": (extra.get("deerflow_tool_meta") or {}).get("status")
                or message.get("status"),
                "truncated": truncated,
                **({"model_error_fallback": True} if model_error_fallback else {}),
                **(
                    {"timing": TimingOptions().project(extra.get(KEY))}
                    if kind in {"assistant", "tool"}
                    else {}
                ),
                **({"content": content} if include_content else {}),
            }
        )
    summary = values.get("summary_text") or ""
    return {
        "messages": messages,
        "summary": fingerprint(summary),
        "summary_text": str(summary)[:text_limit],
        "summary_truncated": (
            text_limit is not None and len(str(summary)) > text_limit
        ),
        "next": tuple(snapshot.next or ()),
        "versions": getattr(snapshot, "channel_versions", {}) or {},
        "update_source": (getattr(snapshot, "metadata", {}) or {}).get("source"),
        "versions_seen": getattr(snapshot, "versions_seen", {}) or {},
        "created_at": snapshot.created_at,
        "thread_id": (snapshot.config or {}).get("configurable", {}).get("thread_id"),
        "checkpoint_id": (snapshot.config or {})
        .get("configurable", {})
        .get("checkpoint_id"),
        "checkpoint_ns": (snapshot.config or {})
        .get("configurable", {})
        .get("checkpoint_ns", ""),
        "omitted_message_count": len(values.get("messages", ())) - len(messages),
    }


def transition(before, after, *, include_comparison=False):
    previous = {message["id"]: message for message in before["messages"]}
    current = {message["id"]: message for message in after["messages"]}
    removed = previous.keys() - current.keys()
    replaced = set()
    # DynamicContext rekeys a visible user X to X__user. Content equality alone
    # cannot prove identity: a later execution may repeat the exact same text.
    for message in after["messages"]:
        original = message["id"].removesuffix("__user")
        if (
            message["kind"] == "user"
            and original != message["id"]
            and original in removed
            and previous[original]["fingerprint"] == message["fingerprint"]
        ):
            removed.remove(original)
            replaced.add(message["id"])
    summary_changed = before["summary"] != after["summary"]
    rows = []
    if removed or summary_changed:

        def changed_summarizer(mapping):
            previous_versions = before.get(mapping, {})
            return any(
                "Summarization" in node
                and not node.startswith("branch:")
                and version != previous_versions.get(node)
                for node, version in after.get(mapping, {}).items()
            )

        ran_summarizer = changed_summarizer("versions_seen") or changed_summarizer(
            "versions"
        )
        manual_node = "manual_compaction"
        before_seen = before.get("versions_seen", {})
        after_seen = after.get("versions_seen", {})
        # The host writes summary_text on every manual compaction, even
        # when the text is identical. An inherited node marker alone is
        # insufficient evidence that a generic state edit is a compaction.
        summary_version = after.get("versions", {}).get("summary_text")
        summary_written = summary_version is not None and summary_version != before.get(
            "versions", {}
        ).get("summary_text")
        manual_compaction = (
            after.get("update_source") == "update"
            and manual_node in after_seen
            and bool(removed)
            and len(current) < len(previous)
            and bool(after["summary_text"].strip())
            and (
                summary_changed
                or summary_written
                or after_seen[manual_node] != before_seen.get(manual_node)
            )
        )
        compaction = (
            manual_compaction
            or ran_summarizer
            or (
                summary_changed
                and any("Summarization" in node for node in before["next"])
            )
        )
        rows.append(
            {
                "kind": "compaction" if compaction else "state_change",
                "text": (
                    "已移除部分消息，摘要未改变。"
                    if compaction and not summary_changed
                    else after["summary_text"]
                    if summary_changed
                    else "保存的消息集合发生变化；不能据此认定为压缩。"
                ),
                "before_count": len(previous),
                "after_count": len(current),
                "truncated": after["summary_truncated"] if summary_changed else False,
            }
        )
        if compaction and include_comparison:

            def displayed(message):
                return {
                    key: value for key, value in message.items() if key != "fingerprint"
                }

            rows[-1]["comparison"] = {
                "source": "checkpoint_diff",
                "before_checkpoint_id": before.get("checkpoint_id"),
                "after_checkpoint_id": after.get("checkpoint_id"),
                "before_summary": before.get("summary_text", ""),
                "after_summary": after["summary_text"],
                "removed_messages": [
                    displayed(message)
                    for message in before["messages"]
                    if message["id"] in removed
                ],
                "retained_messages": [
                    displayed(message) for message in after["messages"]
                ],
                "omitted_before_count": before.get("omitted_message_count", 0),
                "omitted_after_count": after.get("omitted_message_count", 0),
            }
    for message in after["messages"]:
        if message["id"] in replaced:
            continue
        old = previous.get(message["id"])
        if old is None or old["fingerprint"] != message["fingerprint"]:
            row = {
                key: value
                for key, value in message.items()
                if key not in {"fingerprint", "content"}
            }
            content = message.get("content")
            if isinstance(content, list) and any(
                block["type"] != "text" for block in content
            ):
                row["content"] = content
            rows.append({**row, "updated": old is not None})
    for index, row in enumerate(rows):
        row.update(
            checkpoint_id=after["checkpoint_id"],
            checkpoint_ns=after.get("checkpoint_ns", ""),
            thread_id=after.get("thread_id"),
            created_at=after["created_at"],
            row_id=f"{after.get('checkpoint_ns', '')}:{after['checkpoint_id']}:{index}",
        )
    return rows


EMPTY = {"messages": [], "summary": fingerprint(""), "next": ()}


async def read_checkpoint_tuple(accessor, selection):
    """Read a raw checkpoint from either host state reader."""
    reader = accessor if hasattr(accessor, "aget_tuple") else accessor.checkpointer
    return await reader.aget_tuple(selection)


async def read_page(accessor, config, limit=24, text_limit=TEXT_LIMIT):
    """Follow one branch's parents. Retain only two materialized snapshots at a time."""
    blocks = []
    warnings = []
    seen = set()
    scope = {
        key: config["configurable"].get(key, "")
        for key in ("thread_id", "checkpoint_ns")
    }

    async def saved_state(selection):
        saved = await read_checkpoint_tuple(accessor, selection)
        if saved is None:
            return None
        # Pin the exact tuple selected above, including when reading latest state.
        snapshot = await accessor.aget(getattr(saved, "config", selection))
        raw_checkpoint = getattr(saved, "checkpoint", {}) or {}
        pending_nodes = tuple(
            key.removeprefix("branch:to:")
            for key in raw_checkpoint.get("channel_values", {})
            if key.startswith("branch:to:")
        )
        return SimpleNamespace(
            values=snapshot.values,
            config=snapshot.config,
            parent_config=snapshot.parent_config,
            next=snapshot.next or pending_nodes,
            created_at=snapshot.created_at,
            channel_versions=(getattr(saved, "checkpoint", {}) or {}).get(
                "channel_versions", {}
            ),
            metadata=getattr(saved, "metadata", {}) or {},
            versions_seen=raw_checkpoint.get("versions_seen", {}),
        )

    current = await saved_state(config)
    if current is None:
        warnings.append("此位置没有可读取的 checkpoint；可能未持久化或已被清理。")
    row_count = 0
    current_projection = None
    full_text = text_limit is None
    while current and (current.config or {}).get("configurable", {}).get(
        "checkpoint_id"
    ):
        current_config = current.config["configurable"]
        checkpoint_id = current_config["checkpoint_id"]
        if checkpoint_id in seen:
            warnings.append("父链出现循环，已停止读取。")
            current = None
            break
        seen.add(checkpoint_id)
        if current_projection is None:
            current_projection = project(
                current, text_limit=text_limit, include_content=full_text
            )
        parent_config = current.parent_config
        if parent_config:
            parent_values = parent_config.get("configurable", {})
            if parent_values.get("thread_id") != config["configurable"][
                "thread_id"
            ] or parent_values.get("checkpoint_ns", "") != config["configurable"].get(
                "checkpoint_ns", ""
            ):
                raise ValueError("Invalid checkpoint parent scope")
            parent = await saved_state(parent_config)
            if not parent or not (parent.config or {}).get("configurable", {}).get(
                "checkpoint_id"
            ):
                warnings.append(
                    "较早 checkpoint 已缺失；以下最早一段仅代表仍保存的快照，历史不完整。"
                )
                parent = None
        else:
            parent = None
        parent_projection = (
            project(parent, text_limit=text_limit, include_content=full_text)
            if parent
            else EMPTY
        )
        rows = transition(
            parent_projection, current_projection, include_comparison=full_text
        )
        blocks.append((checkpoint_id, rows))
        row_count += len(rows)
        current = parent
        current_projection = parent_projection
        if len(blocks) >= limit or row_count >= 120:
            break
    return {
        **scope,
        "rows": [row for _, rows in reversed(blocks) for row in rows],
        # Keep even checkpoints that emit no rows. Timing-only records can
        # belong there, including when their message anchor is on another page.
        "checkpoint_ids": [cid for cid, _ in reversed(blocks)],
        "scanned": len(blocks),
        "warnings": warnings,
        "next_checkpoint": current.config["configurable"]["checkpoint_id"]
        if current
        else None,
    }
