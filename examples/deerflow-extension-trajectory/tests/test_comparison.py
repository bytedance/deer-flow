from types import SimpleNamespace

from deerflow_extension_trajectory.checkpoints import project, transition


def state(messages, summary, cid, next_nodes=()):
    return SimpleNamespace(
        values={"messages": messages, "summary_text": summary},
        config={"configurable": {"checkpoint_id": cid}},
        next=next_nodes,
        created_at="now",
    )


def test_comparison_keeps_full_visible_content_in_saved_order():
    user = {"type": "human", "id": "u", "content": "request"}
    hidden = {
        "type": "human",
        "id": "h",
        "content": "hidden",
        "additional_kwargs": {"hide_from_ui": True},
    }
    plain = {"type": "text", "text": "First piece"}
    text = {"type": "text", "text": "see image"}
    image = {"type": "image_url", "image_url": {"url": "https://example.com/image.png"}}
    removed = {
        "type": "ai",
        "id": "a",
        "tool_calls": [{"id": "call", "name": "read_file", "args": {"path": "file"}}],
        "content": [
            plain["text"],
            {**text, "signature": "hidden metadata on a text block"},
            {
                "type": "thinking",
                "thinking": "hidden body",
                "signature": "hidden signature",
            },
            {
                "type": "image_url",
                "image_url": {
                    **image["image_url"],
                    "signature": "hidden image metadata",
                },
            },
            {"type": "redacted_thinking", "data": "hidden encrypted payload"},
        ],
    }
    tool = {
        "type": "tool",
        "id": "t",
        "tool_call_id": "call",
        "content": "result " * 1000,
    }
    native_image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "aW1hZ2U="},
    }
    keep = {
        "type": "ai",
        "id": "keep",
        "content": [
            {"type": "reasoning", "text": "hidden retained reasoning"},
            {
                **native_image,
                "source": {
                    **native_image["source"],
                    "signature": "hidden source metadata",
                },
            },
        ],
    }
    before_summary, after_summary = "old " * 1500, "new " * 1500
    before = project(
        state(
            [hidden, user, removed, tool, keep],
            before_summary,
            "before",
            ("Summarization.before_model",),
        ),
        text_limit=None,
        include_content=True,
    )
    after = project(
        state([keep], after_summary, "after"),
        text_limit=None,
        include_content=True,
    )
    row = transition(before, after, include_comparison=True)[0]
    assert row["kind"] == "compaction"
    comparison = row["comparison"]
    assert comparison["before_checkpoint_id"] == "before"
    assert comparison["after_checkpoint_id"] == "after"
    assert comparison["before_summary"] == before_summary
    assert comparison["after_summary"] == after_summary
    assert [m["id"] for m in comparison["removed_messages"]] == ["u", "a", "t"]
    assert comparison["removed_messages"][1]["content"] == [plain, text, image]
    assert comparison["removed_messages"][1]["text"] == "First piece\nsee image"
    assert comparison["removed_messages"][2]["content"] == tool["content"]
    assert [m["id"] for m in comparison["retained_messages"]] == ["keep"]
    assert comparison["retained_messages"][0]["content"] == [native_image]
    assert removed["content"][2]["signature"] == "hidden signature"
    assert comparison["omitted_before_count"] == 1
    assert comparison["omitted_after_count"] == 0
