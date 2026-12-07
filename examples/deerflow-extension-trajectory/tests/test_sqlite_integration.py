"""Real checkpoint/route integration; all databases and images are temporary."""

import io
import zipfile
from functools import partial

import pytest
from fastapi.testclient import TestClient

from trajectory_plugin_gateway import (
    IMAGE_PATH,
    LONG_RESULT,
    OTHER_THREAD,
    PNG,
    PRIVATE_SIGNATURE,
    PRIVATE_THINKING,
    THREAD,
    TIMING_THREAD,
    VISIBLE_ANSWER,
    VISIBLE_IMAGE_URL,
    VISIBLE_PLAIN_TEXT,
    VISIBLE_TEXT_BLOCK,
    create_app,
    state_accessor,
)

BASE = f"/api/ext-trajectory/threads/{THREAD}"
ALICE = {"x-test-user": "alice"}
BOB = {"x-test-user": "bob"}
ARTIFACT = f"/api/threads/{THREAD}/artifacts{IMAGE_PATH}"


def read_all(client):
    batches, cursor, seen = [], None, set()
    while True:
        response = client.get(
            BASE + "/checkpoints",
            headers=ALICE,
            params={"cursor": cursor} if cursor else {},
        )
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        page = response.json()
        assert not page["warnings"]
        batches.append(page["rows"])
        cursor = page["next_cursor"]
        if not cursor:
            break
        assert cursor not in seen
        seen.add(cursor)
    assert len(batches) > 1
    return [row for batch in reversed(batches) for row in batch]


def test_sqlite_reopen_restores_pre_compaction_history_and_export(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        before = read_all(client)
        response = client.get(BASE + "/export", headers=ALICE)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-disposition"].startswith("attachment;")
        export = response.json()
        assert export["history_complete"]
        assert export["scanned"] > 24
        assert [row["kind"] for row in export["rows"]] == [
            "user",
            "assistant",
            "tool",
            "assistant",
            "compaction",
            "user",
            "assistant",
        ]
        assert export["rows"][2]["text"] == LONG_RESULT
        comparison = export["rows"][4]["comparison"]
        assert comparison["removed_messages"][2]["text"] == LONG_RESULT
        assert comparison["after_summary"] == "COMPACTED: first turn researched"
        assert comparison["removed_messages"][1]["content"] == [
            {"type": "text", "text": VISIBLE_PLAIN_TEXT},
            {"type": "text", "text": VISIBLE_TEXT_BLOCK},
            {"type": "image_url", "image_url": {"url": VISIBLE_IMAGE_URL}},
        ]
        assert PRIVATE_THINKING not in response.text
        assert PRIVATE_SIGNATURE not in response.text
        detail = client.get(
            BASE + "/compaction",
            headers=ALICE,
            params={"cursor": before[4]["comparison_cursor"]},
        )
        assert detail.status_code == 200, detail.text
        assert detail.json() == comparison
        assert before[1]["text"] == VISIBLE_ANSWER
        assert before[2]["truncated"]
        assert export["rows"][1]["tool_calls"][0]["name"] == "read_file"
    # New app, saver and connection. No writes/seeding on reopen, so this must
    # come from persisted SQLite, including messages absent from latest state.
    with TestClient(create_app(tmp_path, seed=False)) as client:
        assert read_all(client) == before
        reopened = client.get(BASE + "/export", headers=ALICE).json()
        assert reopened["rows"] == export["rows"]
        assert reopened["head_checkpoint_id"] == export["head_checkpoint_id"]
        accessor, config = state_accessor(client.app)
        current = client.portal.call(accessor.aget, config)
        assert "u1" not in [message.id for message in current.values["messages"]]
        assert client.get(ARTIFACT, headers=ALICE).content == PNG
        archive = client.get(BASE + "/export?format=markdown", headers=ALICE)
        assert archive.status_code == 200, archive.text
        with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
            markdown = bundle.read("trajectory.md").decode()
            assert "FIRST-TURN" in markdown and "LATEST-TURN" in markdown
            assert LONG_RESULT in markdown
            assert VISIBLE_ANSWER in markdown and VISIBLE_IMAGE_URL in markdown
            assert PRIVATE_THINKING not in markdown
            assert PRIVATE_SIGNATURE not in markdown
            assert "#### 压缩前" in markdown and "#### 压缩后" in markdown
            images = [name for name in bundle.namelist() if name.startswith("images/")]
            assert len(images) == 1
            assert images[0] in markdown
            assert bundle.read(images[0]) == PNG


def test_unsupported_image_reader_preserves_the_markdown_download(
    tmp_path, monkeypatch
):
    from deerflow_extension_trajectory import gateway

    with TestClient(create_app(tmp_path)) as client:
        monkeypatch.delattr(gateway.os, "O_NOFOLLOW", raising=False)
        response = client.get(BASE + "/export?format=markdown", headers=ALICE)
        assert response.status_code == 200
        assert response.headers["x-trajectory-warnings"] == "1"
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert not any(p.startswith("images/") for p in archive.namelist())
            markdown = archive.read("trajectory.md").decode()
            notes = archive.read("EXPORT_NOTES.txt").decode()
        assert LONG_RESULT in markdown
        assert "当前平台不支持安全读取上传图片" in markdown
        assert "当前平台不支持安全读取上传图片" in notes


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.asyncio
async def test_cancelled_export_keeps_slot_until_packaging_finishes(
    tmp_path, monkeypatch, timeout
):
    import asyncio
    import threading

    import httpx
    from deerflow_extension_trajectory import gateway

    entered, release = threading.Event(), threading.Event()
    stops = []

    async def collect(*args, **kwargs):
        return {}

    def package(data, format, image_reader, stop):
        stops.append(stop)
        entered.set()
        assert release.wait(4)
        return b"{}", []

    monkeypatch.setattr(gateway, "collect_export", collect)
    monkeypatch.setattr(gateway, "build_download", package)
    if timeout:
        monkeypatch.setattr(gateway, "EXPORT_TIMEOUT_SECONDS", 0.2)

    app = create_app(tmp_path, seed=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        request = asyncio.create_task(client.get(BASE + "/export", headers=ALICE))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            if timeout:
                timed_out = await asyncio.wait_for(request, 1)
                assert timed_out.status_code == 503
                assert "导出超过" in timed_out.json()["detail"]
                assert stops[0].is_set()
            else:
                request.cancel()
                assert await asyncio.to_thread(stops[0].wait, 1)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            response = await asyncio.wait_for(
                client.get(BASE + "/export", headers=ALICE), 1
            )
            assert response.status_code == 503, response.text
            assert "上一次导出正在结束" in response.json()["detail"]
            assert len(stops) == 1
        finally:
            release.set()

        async with asyncio.timeout(2):
            while True:
                response = await client.get(BASE + "/export", headers=ALICE)
                if response.status_code != 503:
                    break
                await asyncio.sleep(0.01)
        assert response.status_code == 200
        assert len(stops) == 2


def test_compaction_comparison_is_full_lazy_owner_scoped_and_survives_reopen(
    tmp_path, monkeypatch
):
    from deerflow_extension_trajectory import gateway

    with TestClient(create_app(tmp_path)) as client:
        rows = read_all(client)
        compact = next(row for row in rows if row["kind"] == "compaction")
        assert "comparison" not in compact  # Large content is read only on expansion.
        cursor = compact["comparison_cursor"]
        url = BASE + "/compaction"
        assert (
            client.get(
                f"/api/ext-trajectory/threads/{OTHER_THREAD}/compaction",
                headers=BOB,
                params={"cursor": cursor},
            ).status_code
            == 409
        )
        assert client.get(url, params={"cursor": cursor}).status_code == 401
        assert (
            client.get(url, headers=BOB, params={"cursor": cursor}).status_code == 404
        )
        assert (
            client.get(url, headers=ALICE, params={"cursor": cursor + "x"}).status_code
            == 409
        )
        response = client.get(url, headers=ALICE, params={"cursor": cursor})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        comparison = response.json()
        assert comparison["source"] == "checkpoint_diff"
        assert [m["id"] for m in comparison["removed_messages"]] == ["u1", "a1", "t1"]
        assert comparison["removed_messages"][1]["tool_calls"][0]["name"] == "read_file"
        assert comparison["removed_messages"][2]["text"] == LONG_RESULT
        assert comparison["after_summary"] == "COMPACTED: first turn researched"
        assert comparison["before_summary"] == ""
        assert [m["id"] for m in comparison["retained_messages"]] == ["a2"]
        monkeypatch.setattr(gateway, "MAX_COMPARISON_BYTES", 10)
        assert (
            client.get(url, headers=ALICE, params={"cursor": cursor}).status_code == 413
        )

    monkeypatch.undo()
    with TestClient(create_app(tmp_path, seed=False)) as client:
        compact = next(row for row in read_all(client) if row["kind"] == "compaction")
        response = client.get(
            BASE + "/compaction",
            headers=ALICE,
            params={"cursor": compact["comparison_cursor"]},
        )
        assert response.json() == comparison
        client.portal.call(
            partial(client.app.state.thread_store.delete, THREAD, user_id="alice")
        )
        assert (
            client.get(
                BASE + "/compaction",
                headers=ALICE,
                params={"cursor": compact["comparison_cursor"]},
            ).status_code
            == 404
        )


def test_comparison_rejects_missing_history_and_non_compaction_checkpoint(tmp_path):
    from deerflow_extension_trajectory.gateway import CursorSigner

    with TestClient(create_app(tmp_path)) as client:
        first = client.app.state.first_checkpoint["configurable"]["checkpoint_id"]
        cursor = CursorSigner().encode(
            "alice", THREAD, "comparison", checkpoint_id=first
        )
        assert (
            client.get(
                BASE + "/compaction", headers=ALICE, params={"cursor": cursor}
            ).status_code
            == 409
        )
        compact = next(row for row in read_all(client) if row["kind"] == "compaction")
        client.portal.call(client.app.state.checkpointer.adelete_thread, THREAD)
        response = client.get(
            BASE + "/compaction",
            headers=ALICE,
            params={"cursor": compact["comparison_cursor"]},
        )
        assert response.status_code == 409
        assert "快照" in response.json()["detail"]


def test_real_owner_acl_cursor_scope_account_switch_and_deleted_thread(
    tmp_path, monkeypatch
):
    import secrets
    from deerflow_extension_trajectory.gateway import CURSOR_SECRET_ENV

    monkeypatch.setenv(CURSOR_SECRET_ENV, secrets.token_hex(32))
    with TestClient(create_app(tmp_path)) as client:
        routes = [
            BASE + "/checkpoints",
            BASE + "/export",
            BASE + "/export?format=markdown",
            ARTIFACT,
        ]
        for url in routes:
            assert client.get(url).status_code == 401
            assert client.get(url, headers=BOB).status_code == 404
        assert not client.app.state.reads
        page = client.get(routes[0], headers=ALICE).json()
        cursor = page["next_cursor"]
        assert cursor
        # Same browser/client, different user. Ownership wins even with a
        # previously issued signed cursor and cached image URL.
        assert (
            client.get(routes[0], headers=BOB, params={"cursor": cursor}).status_code
            == 404
        )
        assert client.get(ARTIFACT, headers=BOB).status_code == 404
        other_url = f"/api/ext-trajectory/threads/{OTHER_THREAD}/checkpoints"
        assert (
            client.get(other_url, headers=BOB, params={"cursor": cursor}).status_code
            == 409
        )
        assert client.get(other_url, headers=BOB).status_code == 200
        empty_export = f"/api/ext-trajectory/threads/{TIMING_THREAD}/export"
        assert client.get(empty_export, headers=ALICE).status_code == 404
        assert (
            client.get(
                routes[0], headers=ALICE, params={"cursor": cursor + "x"}
            ).status_code
            == 409
        )
    with TestClient(create_app(tmp_path, seed=False)) as replica:
        response = replica.get(routes[0], headers=ALICE, params={"cursor": cursor})
        assert response.status_code == 200 and response.json()["rows"]

    monkeypatch.setenv(CURSOR_SECRET_ENV, secrets.token_hex(32))
    with TestClient(create_app(tmp_path, seed=False)) as client:
        assert (
            client.get(routes[0], headers=ALICE, params={"cursor": cursor}).status_code
            == 409
        )
        assert client.get(routes[0], headers=ALICE).status_code == 200
        client.portal.call(
            partial(client.app.state.thread_store.delete, THREAD, user_id="alice")
        )
        read_count = len(client.app.state.reads)
        for url in routes[:3]:
            assert client.get(url, headers=ALICE).status_code == 404
        # Host artifact reads allow absent metadata; real thread deletion also
        # removes files. Check the missing-file case separately, without
        # pretending the plugin owns the host artifact authorization policy.
        from deerflow.config.paths import get_paths

        get_paths().sandbox_uploads_dir(THREAD, user_id="alice").joinpath(
            "image_1.png"
        ).unlink()
        assert client.get(ARTIFACT, headers=ALICE).status_code == 404
        assert len(client.app.state.reads) == read_count
