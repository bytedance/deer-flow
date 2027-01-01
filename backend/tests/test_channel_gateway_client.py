"""Channel HTTP contracts at the Gateway transport boundary."""

import json

import httpx
import pytest

from app.channels.gateway_client import ChannelGatewayClient, GatewayAPIStatusError, GatewayBadRequestError, GatewayConflictError, StreamPart

pytestmark = pytest.mark.asyncio


async def test_thread_requests_preserve_base_path_owner_and_explicit_metadata_reset():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"thread_id": "t", "values": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://gateway/api", headers={"X-Internal": "token"}) as http:
        threads = ChannelGatewayClient(http).threads
        owner = {"X-Owner": "alice"}
        assert (await threads.create(metadata={"provider": "im"}, headers=owner))["thread_id"] == "t"
        await threads.create(thread_id="t", metadata={})
        await threads.get("t", headers=owner)
        await threads.update("t", metadata={"model": None}, headers=owner)
        assert (await threads.get_state("t", headers=owner))["values"] == {}
        await threads.delete("t", headers=owner)
        await threads.get("a/b?#")
        await threads.get("..")

    assert [(r.method, r.url.raw_path, json.loads(r.content) if r.content else None) for r in requests] == [
        ("POST", b"/api/threads", {"metadata": {"provider": "im"}}),
        ("POST", b"/api/threads", {"thread_id": "t"}),
        ("GET", b"/api/threads/t", None),
        ("PATCH", b"/api/threads/t", {"metadata": {"model": None}}),
        ("GET", b"/api/threads/t/state?subgraphs=false", None),
        ("DELETE", b"/api/threads/t", None),
        ("GET", b"/api/threads/a%2Fb%3F%23", None),
        ("GET", b"/api/threads/%2E%2E", None),
    ]
    assert all(r.headers["X-Internal"] == "token" for r in requests)
    assert [r.headers.get("X-Owner") for r in requests] == ["alice", None, "alice", "alice", "alice", "alice", None, None]


async def test_run_requests_keep_headers_out_of_the_body_and_decode_incremental_sse():
    requests = []

    async def frames():
        yield b": heartbeat\r\n\r\nid: 7\r\nevent: values\r"
        yield b'\ndata: {"reply":\ndata: "one\xe2'
        yield b'\x80\xa8two"}\n\n: heartbeat\n\nevent:error\ndata:\n\n'
        yield b"id:\nevent: note\ndata: first\ndata: second\n\nevent: gap\ndata: {}\n\nevent: end\ndata: null"

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/stream"):
            return httpx.Response(200, headers={"Content-Type": "text/event-stream; charset=utf-8"}, content=frames())
        return httpx.Response(200, json={"status": "running"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://gateway/api/", headers={"X-CSRF-Token": "csrf"}) as http:
        runs = ChannelGatewayClient(http).runs
        headers = {"Idempotency-Key": "key", "X-Owner": "alice"}
        fields = {"input": {"messages": []}, "config": {}, "context": {"flag": False}, "multitask_strategy": "reject"}
        await runs.create("t", "lead_agent", headers=headers, metadata=None, **fields)
        status = await runs.wait("t", "lead_agent", headers=headers, on_disconnect="continue", **fields)
        assert status == {"status": "running"}
        stream = runs.stream("t", "lead_agent", headers=headers, on_disconnect="continue", stream_mode=["messages-tuple", "values"], **fields)
        assert [part async for part in stream] == [
            StreamPart("values", {"reply": "one\u2028two"}, "7"),
            StreamPart("error", None, "7"),
            StreamPart("note", "first\nsecond"),
            StreamPart("gap", {}),
            StreamPart("end", None),
        ]

    assert [r.url.path for r in requests] == ["/api/threads/t/runs", "/api/threads/t/runs/wait", "/api/threads/t/runs/stream"]
    assert all(r.method == "POST" and r.headers["X-CSRF-Token"] == "csrf" and all(r.headers[k] == v for k, v in headers.items()) for r in requests)
    assert requests[-1].headers["Accept"] == "text/event-stream"
    common = {"assistant_id": "lead_agent", **fields}
    defaults = {"stream_resumable": False, "stream_subgraphs": False}
    assert [json.loads(r.content) for r in requests] == [
        {**common, **defaults, "stream_mode": "values"},
        {**common, "on_disconnect": "continue"},
        {**common, **defaults, "on_disconnect": "continue", "stream_mode": ["messages-tuple", "values"]},
    ]


@pytest.mark.parametrize("status,error", [(400, GatewayBadRequestError), (404, GatewayAPIStatusError), (409, GatewayConflictError), (502, GatewayAPIStatusError)])
async def test_stream_rejection_reads_status_and_detail_before_closing(status, error):
    async def body():
        yield b"bad gateway" if status == 502 else b'{"detail":"rejected"}'

    response = httpx.Response(status, content=body())
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response), base_url="http://gateway/api") as http:
        with pytest.raises(error) as caught:
            await anext(ChannelGatewayClient(http).runs.stream("t", "lead_agent"))

    assert type(caught.value) is error
    assert caught.value.status_code == status
    assert caught.value.response is response and response.is_closed
    assert caught.value.body == ("bad gateway" if status == 502 else {"detail": "rejected"})
    assert str(caught.value) == f"HTTP {status}: " + ("bad gateway" if status == 502 else "rejected")


async def test_payload_serializes_yaml_dates_and_non_json_scalars_across_all_endpoints():
    from datetime import date
    from uuid import UUID

    import yaml

    loaded = yaml.safe_load("report_date: 2026-12-31\ncreated_at: 2026-12-31T10:30:00Z\n")
    assert isinstance(loaded["report_date"], date)
    context = {
        **loaded,
        "run_uid": UUID("12345678-1234-5678-1234-567812345678"),
        "tags": ("daily",),
        date(2026, 12, 31): "by-date",
    }

    requests = []

    async def frames():
        yield b"event: end\ndata: null\n\n"

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/stream"):
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=frames())
        return httpx.Response(200, json={"thread_id": "t", "status": "ok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://gateway/api") as http:
        client = ChannelGatewayClient(http)
        await client.threads.create(metadata={"report_date": loaded["report_date"]})
        await client.threads.update("t", metadata={"report_date": loaded["report_date"], "model": None})
        await client.runs.create("t", "lead_agent", context=context)
        await client.runs.wait("t", "lead_agent", context=context)
        assert [part async for part in client.runs.stream("t", "lead_agent", context=context)] == [StreamPart("end", None)]

    expected_context = {
        "report_date": "2026-12-31",
        "created_at": "2026-12-31T10:30:00+00:00",
        "run_uid": "12345678-1234-5678-1234-567812345678",
        "tags": ["daily"],
        "2026-12-31": "by-date",
    }
    bodies = [json.loads(r.content) for r in requests]
    assert bodies[0] == {"metadata": {"report_date": "2026-12-31"}}
    assert bodies[1] == {"metadata": {"report_date": "2026-12-31", "model": None}}
    assert bodies[2]["context"] == expected_context
    assert bodies[3]["context"] == expected_context
    assert bodies[4]["context"] == expected_context
