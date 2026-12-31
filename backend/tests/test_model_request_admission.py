"""Offline request pacing, queue lifecycle, and model-factory integration."""

import asyncio
import gc
import json
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import yaml
from langchain_core.messages import AIMessage, FunctionMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.tools import tool
from pydantic import BaseModel, ValidationError

from deerflow.config.model_config import RequestAdmissionConfig
from deerflow.models import request_admission as admission


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(admission, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def advancing_clock(clock, monkeypatch):
    def sleep(delay):
        assert 0 < delay <= 0.05
        clock[0] = round(clock[0] + delay, 9)

    async def asleep(delay):
        sleep(delay)
        await asyncio.sleep(0)

    monkeypatch.setattr(admission, "asyncio", SimpleNamespace(sleep=asleep))
    monkeypatch.setattr(admission, "time", SimpleNamespace(sleep=sleep))
    return clock


def test_pacing_has_no_catch_up_burst(clock):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60))
    assert limiter.acquire(blocking=False)
    assert not limiter.acquire(blocking=False)
    clock[0] = 0.999
    assert not limiter.acquire(blocking=False)
    clock[0] = 1
    assert limiter.acquire(blocking=False)
    clock[0] = 100
    assert limiter.acquire(blocking=False)
    assert not limiter.acquire(blocking=False)


def test_high_rpm_wait_tracks_next_admission(clock):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=6000))
    limiter.acquire()
    assert limiter._delay(300) == pytest.approx(0.01)
    clock[0] = 0.009
    assert limiter._delay(300) == pytest.approx(0.001)
    clock[0] = 0.02
    # A non-head waiter must yield, rather than spin on an overdue schedule.
    assert 0 < limiter._delay(300) <= 0.01


@pytest.mark.asyncio
async def test_fifo_cancellation_and_queue_capacity(clock):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60, max_queue_size=2))
    await limiter.aacquire()
    first = asyncio.create_task(limiter.aacquire())
    second = asyncio.create_task(limiter.aacquire())
    await asyncio.sleep(0)
    try:
        with pytest.raises(admission.AdmissionError, match="queue is full"):
            await limiter.aacquire()
        assert not limiter.acquire(blocking=False)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        clock[0] = 1
        assert await asyncio.wait_for(second, 1)
        assert not limiter._waiters
    finally:
        for task in (first, second):
            task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.asyncio
async def test_wait_deadline_does_not_spend_a_permit(clock):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=1, max_wait_seconds=1))
    await limiter.aacquire()
    waiter = asyncio.create_task(limiter.aacquire())
    await asyncio.sleep(0)
    clock[0] = 2
    with pytest.raises(admission.AdmissionError, match="timed out"):
        await asyncio.wait_for(waiter, 1)
    assert not limiter._waiters
    clock[0] = 60
    assert limiter.acquire(blocking=False)


@pytest.mark.parametrize("rpm,tpm", [(1, None), (6000, 10)])
def test_sync_and_foreign_loops_share_one_budget(monkeypatch, rpm, tpm):
    # Each contender sees a fresh second. At 6000 RPM only TPM can block it.
    monkeypatch.setattr(admission, "monotonic", count().__next__)
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=rpm, tokens_per_minute=tpm))
    barrier = threading.Barrier(8)

    def attempt(index):
        barrier.wait(timeout=5)
        return limiter.acquire(blocking=False, tokens=6) if index % 2 else asyncio.run(limiter.aacquire(blocking=False, tokens=6))

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(attempt, range(8))) == 1
    if tpm:
        assert not limiter.acquire(tokens=5, blocking=False)
        assert limiter.acquire(tokens=4, blocking=False)


def test_rolling_tokens_expire_individually_and_share_rpm_and_cooldown(clock):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60, tokens_per_minute=10))
    with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
        limiter.acquire(tokens=11, blocking=False)
    with pytest.raises(admission.AdmissionError):
        limiter.acquire()  # A hook missing the request weight must fail closed.
    assert not limiter._waiters
    assert limiter.acquire(tokens=6)
    assert not limiter.acquire(tokens=4, blocking=False)
    clock[0] = 10
    assert limiter.acquire(tokens=4)
    clock[0] = 59.999
    assert not limiter.acquire(tokens=1, blocking=False)
    clock[0] = 60
    assert not limiter.acquire(tokens=7, blocking=False)
    assert limiter.acquire(tokens=6, blocking=False)
    limiter.defer_for(15)
    limiter.defer_for(1)
    clock[0] = 70
    assert not limiter.acquire(tokens=4, blocking=False)
    clock[0] = 75
    assert limiter.acquire(tokens=4, blocking=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_token_waiter_blocks_smaller_requests_until_removed(clock, cancel):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60, tokens_per_minute=10, max_wait_seconds=2, max_queue_size=1))
    limiter.acquire(tokens=6)
    clock[0] = 1
    head = asyncio.create_task(limiter.aacquire(tokens=5))
    await asyncio.sleep(0)
    try:
        assert not limiter.acquire(tokens=4, blocking=False)
        with pytest.raises(admission.AdmissionError, match="queue is full"):
            await limiter.aacquire(tokens=4)
        with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
            await limiter.aacquire(tokens=11)
        if cancel:
            head.cancel()
            with pytest.raises(asyncio.CancelledError):
                await head
        else:
            clock[0] = 3
            with pytest.raises(admission.AdmissionError, match="timed out"):
                await asyncio.wait_for(head, 1)
        assert not limiter._waiters
        assert limiter.acquire(tokens=4, blocking=False)
    finally:
        head.cancel()
        await asyncio.gather(head, return_exceptions=True)


@pytest.mark.parametrize("values", [{"requests_per_minute": 0}, {"requests_per_minute": True}, {"requests_per_minute": 1, "max_wait_seconds": float("inf")}, {"requests_per_minute": 1, "max_queue_size": 0}])
def test_invalid_configuration(values):
    with pytest.raises(ValidationError):
        RequestAdmissionConfig(**values)


@pytest.mark.parametrize(
    "values",
    [
        {"requests_per_minute": "60"},
        {"requests_per_minute": " 60 "},
        {"requests_per_minute": 1, "max_queue_size": "512"},
    ],
)
def test_integer_literal_strings_are_accepted(values):
    """``$VAR`` substitution always yields ``str``; an integer literal must still validate."""
    config = RequestAdmissionConfig(**values)
    assert config.requests_per_minute == int(str(values["requests_per_minute"]).strip())
    assert config.max_queue_size == int(str(values.get("max_queue_size", 256)).strip())
    assert type(config.requests_per_minute) is int
    assert type(config.max_queue_size) is int


@pytest.mark.parametrize(
    "values",
    [
        {"requests_per_minute": 60.0},
        {"requests_per_minute": "60.0"},
        {"requests_per_minute": "sixty"},
        {"requests_per_minute": ""},
        {"requests_per_minute": "0"},
        {"requests_per_minute": 1, "max_queue_size": True},
        {"requests_per_minute": 1, "max_queue_size": 256.0},
        {"requests_per_minute": 1, "max_queue_size": "-1"},
        {"requests_per_minute": 1, "tokens_per_minute": 0},
        {"requests_per_minute": 1, "tokens_per_minute": -1},
        {"requests_per_minute": 1, "tokens_per_minute": True},
        {"requests_per_minute": 1, "tokens_per_minute": 1.0},
        {"requests_per_minute": 1, "tokens_per_minute": "1.0"},
        {"requests_per_minute": 1, "output_reserve_tokens": -1},
        {"requests_per_minute": 1, "output_reserve_tokens": False},
        {"requests_per_minute": 1, "output_reserve_tokens": 1.0},
        {"requests_per_minute": 1, "output_reserve_tokens": "1.0"},
    ],
)
def test_non_integer_inputs_remain_rejected(values):
    """Accepting env-substituted integer strings must not reopen the strict check for bools, floats, or other strings."""
    with pytest.raises(ValidationError):
        RequestAdmissionConfig(**values)


def test_env_substitution_reaches_request_admission_from_config_file(monkeypatch, tmp_path):
    """``config.example.yaml`` promises ``$VAR`` for every field, including strict integers."""
    from deerflow.config.app_config import AppConfig

    monkeypatch.setenv("DEER_FLOW_TEST_RPM", "60")
    monkeypatch.setenv("DEER_FLOW_TEST_QUEUE", "512")
    monkeypatch.setenv("DEER_FLOW_TEST_TPM", "1000")
    monkeypatch.setenv("DEER_FLOW_TEST_RESERVE", "20")
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "models": [
                    {
                        "name": "paced",
                        "use": "langchain_openai:ChatOpenAI",
                        "model": "gpt-test",
                        "request_admission": {
                            "requests_per_minute": "$DEER_FLOW_TEST_RPM",
                            "max_queue_size": "$DEER_FLOW_TEST_QUEUE",
                            "tokens_per_minute": "$DEER_FLOW_TEST_TPM",
                            "output_reserve_tokens": "$DEER_FLOW_TEST_RESERVE",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    policy = AppConfig.from_file(str(path)).get_model_config("paced").request_admission

    assert policy == RequestAdmissionConfig(requests_per_minute=60, max_queue_size=512, tokens_per_minute=1000, output_reserve_tokens=20)


def test_sync_timeout_removes_waiter(clock, monkeypatch):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=1, max_wait_seconds=1))
    limiter.acquire()
    monkeypatch.setattr(admission.time, "sleep", lambda _: clock.__setitem__(0, 2))
    with pytest.raises(admission.AdmissionError, match="timed out"):
        limiter.acquire()
    assert not limiter._waiters


@pytest.mark.asyncio
async def test_fifo_prevents_newcomers_overtaking(clock):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60))
    limiter.acquire()
    order = []

    async def wait(index):
        await limiter.aacquire()
        order.append(index)

    first = asyncio.create_task(wait(1))
    second = asyncio.create_task(wait(2))
    await asyncio.sleep(0)
    try:
        clock[0] = 1
        assert not limiter.acquire(blocking=False)
        await asyncio.wait_for(first, 1)
        assert order == [1]
        clock[0] = 2
        await asyncio.wait_for(second, 1)
        assert order == [1, 2]
    finally:
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(admission, "_registry", {})


def test_group_sharing_isolation_and_conflict(registry, clock):
    config = RequestAdmissionConfig(requests_per_minute=60, group="shared")
    a = admission.get_request_admission("a", config)
    assert admission.get_request_admission("b", config) is a
    assert a.acquire(blocking=False)
    assert not admission.get_request_admission("b", config).acquire(blocking=False)
    # An implicit model named 'shared' must not collide with that group.
    b = admission.get_request_admission("shared", RequestAdmissionConfig(requests_per_minute=60))
    assert b.acquire(blocking=False)
    with pytest.raises(ValueError, match="restart"):
        admission.get_request_admission("a", config.model_copy(update={"requests_per_minute": 30}))
    with pytest.raises(ValueError, match="restart"):
        admission.get_request_admission("b", config.model_copy(update={"tokens_per_minute": 1000}))


@pytest_asyncio.fixture
async def admission_models(registry, clock):
    """Keep the factory and OpenAI SDK real; replace only HTTP transport."""
    from deerflow.config.app_config import AppConfig
    from deerflow.models.factory import create_chat_model

    clients = []
    async_clients = []

    def build(name, *, group="shared", status=200, headers=None, model_kwargs=None, use="langchain_openai:ChatOpenAI", **policy):
        requests = []

        def respond(request):
            requests.append((clock[0], json.loads(request.content)))
            if status != 200:
                return httpx.Response(status, headers=headers or {}, json={"error": {"message": "offline provider failure", "type": "rate_limit_error"}})
            if requests[-1][1].get("stream"):
                chunk = {"id": "offline", "model": name, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
            return httpx.Response(200, json={"id": "offline", "model": name, "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]})

        client = httpx.Client(transport=httpx.MockTransport(respond))
        async_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        clients.append(client)
        async_clients.append(async_client)
        config = AppConfig.model_validate(
            {
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "llm_call": {"retry_max_attempts": 1},
                "models": [{"name": name, "use": use, "model": name, "api_key": "offline-test-key", "request_admission": {"requests_per_minute": 6000, "group": group, **policy}}],
            }
        )
        model = create_chat_model(name, app_config=config, attach_tracing=False, http_client=client, http_async_client=async_client, use_responses_api=False, disable_streaming=True, model_kwargs=model_kwargs)
        return model, config, requests

    try:
        yield build
    finally:
        for client in clients:
            client.close()
        for client in async_clients:
            await client.aclose()


@pytest_asyncio.fixture
async def gemini_models(registry, advancing_clock):
    from deerflow.config.app_config import AppConfig
    from deerflow.models.factory import create_chat_model

    clients = []

    def build(name, tpm=1000, *, fail_first=False, **kwargs):
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            if fail_first and len(requests) == 1:
                return httpx.Response(400, json={"error": {"code": 400, "message": "offline failure", "status": "INVALID_ARGUMENT"}})
            body = {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}
            if request.url.path.endswith(":streamGenerateContent"):
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(body)}\n\n")
            return httpx.Response(200, json=body)

        policy = {"requests_per_minute": 60, "tokens_per_minute": tpm}
        profile = {"name": name, "use": "langchain_google_genai:ChatGoogleGenerativeAI", "model": "gemini-3.8-flash", "api_key": "offline-test-key", "request_admission": policy}
        config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "models": [profile]})
        model = create_chat_model(name, app_config=config, attach_tracing=False, client_args={"transport": httpx.MockTransport(respond)}, **kwargs)
        clients.append(model.client)
        return model, requests

    try:
        yield build
    finally:
        for client in clients:
            client.close()
            await client.aio.aclose()


@pytest.fixture
def admission_graphs(monkeypatch, admission_models):
    from langchain.agents import create_agent

    from deerflow.agents.middlewares import llm_error_handling_middleware as errors

    monkeypatch.setattr(errors, "_PROCESS_LIMITER", None)
    monkeypatch.setattr(errors, "_CAP_RESOLVED", False)

    def build(name, *, system_prompt=None, tools=None, **options):
        model, config, requests = admission_models(name, **options)
        graph = create_agent(model=model, system_prompt=system_prompt, tools=tools, middleware=[errors.LLMErrorHandlingMiddleware(app_config=config)])
        return graph, model.rate_limiter, requests

    return build


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [(200, 60), (429, 75)])
async def test_agent_token_budget_counts_system_tools_and_reserve_before_http(admission_graphs, advancing_clock, status, expected):
    from langchain_core.utils.function_calling import convert_to_openai_tool

    def search(query: str) -> str:
        """Find a record by name."""
        return query

    system = "Search the records."
    prompt = "x" * 2400
    payload = {"messages": [("user", prompt)]}
    schemas = [convert_to_openai_tool(search)]
    cost = count_tokens_approximately([SystemMessage(system), HumanMessage(prompt)], tools=schemas) + 32
    options = dict(system_prompt=system, tools=[search], output_reserve_tokens=32, tokens_per_minute=2 * cost - 1)
    first, limiter, requests = admission_graphs("research", status=status, headers={"retry-after": "75"}, **options)
    peer, shared, peer_requests = admission_graphs("writer", **options)
    other, _, other_requests = admission_graphs("other", group="other", **options)
    assert limiter is shared
    first.invoke(payload)
    assert requests[0][1]["tools"] == schemas
    assert not {"request_admission", "tokens_per_minute", "output_reserve_tokens"}.intersection(requests[0][1])
    advancing_clock[0] = 1
    assert (await other.ainvoke(payload))["messages"][-1].content == "done"
    assert (await peer.ainvoke(payload))["messages"][-1].content == "done"
    assert [at for at, _ in requests + other_requests + peer_requests] == [0, 1, expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("status,headers,paused", [(429, {"retry-after": "10"}, True), (429, {"retry-after-ms": "10000"}, True), (429, {"retry-after": "invalid"}, False), (429, {}, False), (503, {"retry-after": "10"}, False)])
async def test_provider_cooldown_reaches_peers_even_on_final_attempt(admission_graphs, clock, mode, status, headers, paused):
    graph, limiter, requests = admission_graphs("research", status=status, headers=headers)
    _, peer, _ = admission_graphs("writer")
    _, independent, _ = admission_graphs("other", group="other")
    payload = {"messages": [("user", "Research this topic")]}
    if mode == "sync":
        graph.invoke(payload)
    else:
        await graph.ainvoke(payload)
    assert len(requests) == 1  # The provider failure really fired; no SDK retry.
    assert peer is limiter
    clock[0] = 1  # Normal RPM spacing has elapsed, but the provider's hint has not.
    assert peer.acquire(blocking=False) is not paused
    assert independent.acquire(blocking=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [False, True], ids=["fifo", "cancelled-head"])
async def test_agent_graphs_resume_after_shared_cooldown(admission_graphs, monkeypatch, clock, cancel_first):
    owner, limiter, failed_requests = admission_graphs("research", status=429, headers={"retry-after": "10"})
    first, _, first_requests = admission_graphs("writer")
    last, _, last_requests = admission_graphs("reviewer")
    payload = {"messages": [("user", "Continue work")]}
    await owner.ainvoke(payload)
    assert len(failed_requests) == 1
    clock[0] = 1
    parked = asyncio.Event()
    original_enqueue = limiter._try_or_enqueue

    def observe_enqueue(**kwargs):
        result = original_enqueue(**kwargs)
        if result[1] is not None:
            parked.set()
        return result

    monkeypatch.setattr(limiter, "_try_or_enqueue", observe_enqueue)
    tasks = []
    try:
        tasks.append(asyncio.create_task(first.ainvoke(payload)))
        await asyncio.wait_for(parked.wait(), 10)
        parked.clear()
        tasks.append(asyncio.create_task(last.ainvoke(payload)))
        await asyncio.wait_for(parked.wait(), 10)
        assert not first_requests and not last_requests
        assert len(limiter._waiters) == 2
        if cancel_first:
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            assert len(limiter._waiters) == 1
        clock[0] = 10
        completed = tasks[1] if cancel_first else tasks[0]
        assert (await asyncio.wait_for(completed, 2))["messages"][-1].content == "done"
        if not cancel_first:
            assert not last_requests
            clock[0] = 11
            await asyncio.wait_for(tasks[1], 2)
        assert [at for at, _ in first_requests] == ([] if cancel_first else [10])
        assert [at for at, _ in last_requests] == ([10] if cancel_first else [11])
        assert not limiter._waiters
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_cooldown_extends_schedule_without_spending_a_permit(clock):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60))
    limiter.defer_for(10)
    clock[0] = 1
    limiter.defer_for(2)
    assert not limiter.acquire(blocking=False)
    clock[0] = 10
    assert limiter.acquire(blocking=False)
    assert not limiter.acquire(blocking=False)
    clock[0] = 11
    assert limiter.acquire(blocking=False)


@pytest.mark.parametrize("delay", [math.inf, math.nan, -1])
def test_invalid_cooldown_preserves_admission(clock, delay):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60))
    with pytest.raises(ValueError, match="finite and non-negative"):
        limiter.defer_for(delay)
    assert limiter.acquire(blocking=False)


def test_cooldown_polling_is_bounded_and_deadline_still_applies(clock, monkeypatch):
    limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60000, max_wait_seconds=1))
    limiter.defer_for(10)
    assert limiter._delay(1) == pytest.approx(0.05)
    monkeypatch.setattr(admission.time, "sleep", lambda _: clock.__setitem__(0, 2))
    with pytest.raises(admission.AdmissionError, match="timed out"):
        limiter.acquire()
    assert not limiter._waiters
    clock[0] = 10
    assert limiter.acquire(blocking=False)


def make_model(monkeypatch, *, name="a", policy=None, provider=False):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.models import factory

    model = ModelConfig(name=name, use="langchain_openai:ChatOpenAI", model="test", api_key="offline-test-key", request_admission=policy)
    config = AppConfig(models=[model], sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"))
    if not provider:
        monkeypatch.setattr(factory, "resolve_class", lambda *args: FakeListChatModel)
    return factory.create_chat_model(name, app_config=config, attach_tracing=False, **({} if provider else {"responses": ["ok"]}))


@pytest.mark.asyncio
async def test_factory_invoke_and_stream_share_budget(monkeypatch, registry, clock):
    policy = RequestAdmissionConfig(requests_per_minute=60, group="account")
    a = make_model(monkeypatch, policy=policy)
    b = make_model(monkeypatch, name="b", policy=policy)
    assert a.rate_limiter is b.rate_limiter
    assert a.invoke("hello").content == "ok"
    pending = asyncio.create_task(b.ainvoke("hello"))
    # Drive the normal BaseChatModel pipeline up to admission, not just a mock.
    for _ in range(100):
        if a.rate_limiter._waiters:
            break
        await asyncio.sleep(0)
    try:
        assert a.rate_limiter._waiters
        assert not pending.done()
        clock[0] = 1
        assert (await asyncio.wait_for(pending, 1)).content == "ok"
        clock[0] = 2
        assert "".join(chunk.content for chunk in a.stream("hello")) == "ok"
        assert not a.rate_limiter.acquire(blocking=False)
        clock[0] = 3
        assert "".join([chunk.content async for chunk in b.astream("hello")]) == "ok"
        assert not a.rate_limiter.acquire(blocking=False)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


def test_real_openai_factory_does_not_forward_policy_or_retry_inside_sdk(monkeypatch, registry):
    model = make_model(monkeypatch, policy=RequestAdmissionConfig(requests_per_minute=30), provider=True)
    assert isinstance(model.rate_limiter, admission.RequestAdmission)
    assert model.max_retries == 0
    assert "request_admission" not in model.model_kwargs
    assert "request_admission" not in model._default_params


def test_disabled_factory_preserves_default(monkeypatch, registry):
    model = make_model(monkeypatch)
    assert model.rate_limiter is None
    assert not admission._registry


@pytest.mark.asyncio
async def test_concurrent_prompts_on_one_model_keep_separate_weights(monkeypatch, registry, advancing_clock):
    prompts = [[HumanMessage("x" * size)] for size in (20, 2400)]
    budget = sum(count_tokens_approximately(prompt) for prompt in prompts)
    model = make_model(monkeypatch, policy=RequestAdmissionConfig(requests_per_minute=60, tokens_per_minute=budget))

    result = await model.agenerate(prompts)
    assert [group[0].text for group in result.generations] == ["ok", "ok"]
    assert advancing_clock[0] == 1
    advancing_clock[0] = 2
    assert not model.rate_limiter.acquire(tokens=1, blocking=False)
    assert (await model.ainvoke(prompts[0])).content == "ok"
    assert advancing_clock[0] == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["stream", "fallback", "v3"])
async def test_tpm_cache_hits_are_free_and_streams_charge_once(monkeypatch, registry, advancing_clock, path):
    from langchain_core.caches import InMemoryCache

    prompt = "hello"
    cost = count_tokens_approximately([HumanMessage(prompt)])
    policy = RequestAdmissionConfig(requests_per_minute=6000, tokens_per_minute=2 * cost, group="shared")
    cached = make_model(monkeypatch, policy=policy)
    cached.cache = InMemoryCache()
    peer = make_model(monkeypatch, name="peer", policy=policy)
    peer.disable_streaming = path == "fallback"
    assert cached.invoke(prompt).content == "ok"
    assert (await cached.ainvoke(prompt)).content == "ok"
    assert advancing_clock[0] == 0
    advancing_clock[0] = 1
    if path == "v3":
        assert peer.stream_events(prompt, version="v3").output.text == "ok"
    else:
        assert "".join(chunk.content for chunk in peer.stream(prompt)) == "ok"
    assert advancing_clock[0] == 1
    advancing_clock[0] = 2
    if path == "v3":
        stream = await peer.astream_events(prompt, version="v3")
        assert (await stream).text == "ok"
    else:
        assert "".join([chunk.content async for chunk in peer.astream(prompt)]) == "ok"
    assert advancing_clock[0] == 60
    assert peer.rate_limiter is cached.rate_limiter
    advancing_clock[0] = 60.5
    assert not peer.rate_limiter.acquire(tokens=1, blocking=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["generate", "agenerate", "batch", "bind", "defaults"])
async def test_tpm_tool_iterator_reaches_every_request(admission_models, advancing_clock, source):
    tools = [{"type": "function", "function": {"name": "search", "description": "Find records"}}]
    options = {"tools": iter(tools)}
    prompts = [[HumanMessage("first")], [HumanMessage("second")]]
    cost = sum(count_tokens_approximately(prompt, tools=tools) for prompt in prompts)
    model, _, requests = admission_models("search", tokens_per_minute=cost, model_kwargs=options if source == "defaults" else None)
    if source == "generate":
        model.generate(prompts, **options)
    elif source == "agenerate":
        await model.agenerate(prompts, **options)
    elif source == "batch":
        model.batch(prompts, config={"max_concurrency": 1}, **options)
    else:
        bound = model.bind(**options) if source == "bind" else model
        bound.invoke(prompts[0])
        await bound.ainvoke(prompts[1])
    assert [body["tools"] for _, body in requests] == [tools, tools]
    assert model.rate_limiter._reserved == cost


@pytest.mark.asyncio
@pytest.mark.parametrize("use", ["langchain_openai:ChatOpenAI", "deerflow.models.mindie_provider:MindIEChatModel"])
async def test_tpm_openai_defaults_preserve_stream_and_overrides(admission_models, advancing_clock, use):
    tools = [{"type": "function", "function": {"name": "search"}}]
    override = [{"type": "function", "function": {"name": "explicit"}}]
    cost = sum(count_tokens_approximately([HumanMessage("hi")], tools=schemas) for schemas in [tools, override])
    bodies = []
    for group, tpm in (("rpm", None), ("tpm", cost)):
        model, _, requests = admission_models("test", use=use, group=group, tokens_per_minute=tpm, model_kwargs={"tools": tools})
        model.disable_streaming = "tool_calling"
        stream = model.stream("hi")
        if tpm:
            model.model_kwargs["tools"][0]["function"]["name"] = "x" * 2400
        assert "".join(chunk.text for chunk in stream) == "done"
        await model.ainvoke("hi", tools=override)
        bodies.append([body for _, body in requests])
        if tpm:
            assert model.rate_limiter._reserved == cost
    assert bodies[0] == bodies[1]
    assert bodies[0][0]["stream"] and bodies[0][0]["tools"][0]["function"]["name"] == "search"
    assert bodies[0][1]["tools"] == override


@pytest.mark.asyncio
async def test_tpm_openai_cache_includes_tool_defaults(admission_models, advancing_clock):
    from langchain_core.caches import InMemoryCache

    model, _, requests = admission_models("defaults", tokens_per_minute=500, model_kwargs={"tools": [{"type": "function", "function": {"name": "search"}}]})
    model.cache = InMemoryCache()
    model.invoke("hi")
    model.model_kwargs["tools"][0]["function"]["name"] = "changed"
    await model.ainvoke("hi")
    model.invoke("hi")
    assert [body["tools"][0]["function"]["name"] for _, body in requests] == ["search", "changed"]


@pytest.mark.asyncio
async def test_tpm_legacy_functions_are_counted_and_preserved(admission_models, clock):
    functions = [{"name": "search", "description": "Find records"}]
    cost = count_tokens_approximately([HumanMessage("hello")], tools=functions)
    model, _, requests = admission_models("search", tokens_per_minute=cost)
    with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
        model.bind(functions=iter([{"name": "search", "description": "x" * 400}])).invoke("hello")
    assert not requests
    await model.ainvoke("hello", functions=iter(functions))
    assert requests[0][1]["functions"] == functions
    assert model.rate_limiter._reserved == cost


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["valid", "invalid", "legacy"])
async def test_tpm_assistant_arguments_before_http(admission_models, advancing_clock, kind):
    args = {"payload": "x" * 4000}
    arguments = json.dumps(args)
    call = {"name": "echo", "id": "tc1", "args": args}
    if kind == "valid":
        prompt = [HumanMessage("hello"), AIMessage("", tool_calls=[call]), ToolMessage("ok", tool_call_id="tc1"), HumanMessage("continue!")]
    elif kind == "invalid":
        arguments = arguments[:-1]
        prompt = [HumanMessage("hi"), AIMessage("", invalid_tool_calls=[{**call, "args": arguments, "error": "bad JSON" * 500}]), ToolMessage("ok", tool_call_id="tc1")]
    else:
        prompt = [HumanMessage("hello"), AIMessage("", additional_kwargs={"function_call": {"name": "echo", "arguments": arguments}}), FunctionMessage("", name="echo")]

    rpm, _, baseline = admission_models("test", group="rpm")
    rpm.invoke(prompt)
    body = baseline[0][1]
    assistant = body["messages"][1]
    function = assistant["function_call"] if kind == "legacy" else assistant["tool_calls"][0]["function"]
    assert function == {"name": "echo", "arguments": arguments}
    assert rpm.rate_limiter._reserved == 0

    blocks = prompt.copy()
    blocks[1] = prompt[1].model_copy(update={"content": []})
    high, _, sent = admission_models("test", group="high", tokens_per_minute=10000)
    high.invoke(prompt)
    cost = high.rate_limiter._reserved
    await high.ainvoke(blocks)
    assert [payload for _, payload in sent] == [body, body]
    assert 1000 <= cost <= 1100
    if kind == "valid":
        assert cost == count_tokens_approximately(prompt)
    assert high.rate_limiter._reserved == 2 * cost

    low, _, blocked = admission_models("test", group="low", tokens_per_minute=100)
    for history in (prompt, blocks):
        with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
            low.invoke(history)
    assert not blocked and low.rate_limiter._reserved == 0
    assert prompt[1].content == "" and blocks[1].content == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "represented, requested, missing",
    [
        ("x", ["x"], 0),  # already covered
        ("x", ["y", "x"], 1),  # only the second call is present
        ("x", ["x", "x"], 1),  # one block covers one occurrence
        ("y", ["x"], 1),  # same ID and name, different arguments
        (None, ["x"], 1),  # empty input
    ],
)
async def test_tpm_assistant_blocks_cover_one_matching_call(admission_models, represented, requested, missing):
    calls = [{"name": "echo", "id": arg, "args": {"payload": arg * 4000}} for arg in requested]
    block = {"type": "tool_use", "id": "x", "name": "echo", "input": {"payload": represented * 4000} if represented else {}}
    message = AIMessage([{"type": "text", "text": "run"}, block], tool_calls=calls)
    original = message.model_copy(deep=True)
    base = count_tokens_approximately([message])
    model, _, sent = admission_models("test", tokens_per_minute=base + 1100 * missing)
    await model.ainvoke([message])
    assistant = sent[0][1]["messages"][0]
    assert [json.loads(tc["function"]["arguments"]) for tc in assistant["tool_calls"]] == [tc["args"] for tc in calls]
    assert message == original
    assert 1000 * missing <= model.rate_limiter._reserved - base <= 1100 * missing


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["queue", "stream", "astream"])
async def test_tpm_dispatch_uses_estimated_snapshot(admission_models, clock, monkeypatch, path):
    class RuntimeState(BaseModel):
        lock: object

    message = HumanMessage(content=[{"type": "text", "text": "a"}], additional_kwargs={"state": RuntimeState(lock=threading.Lock())})
    tools = [{"type": "function", "function": {"name": "search"}}]
    cost = count_tokens_approximately([message], tools=tools)
    model, _, requests = admission_models("search", tokens_per_minute=cost)
    parked, resume = asyncio.Event(), asyncio.Event()

    async def pause(delay):
        parked.set()
        await resume.wait()

    monkeypatch.setattr(admission, "asyncio", SimpleNamespace(sleep=pause))
    task = None
    try:
        if path == "queue":
            model.rate_limiter.defer_for(1)
            task = asyncio.create_task(model.ainvoke([message], tools=tools))
            await asyncio.wait_for(parked.wait(), 10)
        else:
            stream = getattr(model, path)([message], tools=tools)
        assert not requests
        message.content[0]["text"] = "x" * 2400
        tools[0]["function"]["name"] = "changed"
        clock[0] = 1
        resume.set()
        if task is not None:
            assert (await asyncio.wait_for(task, 2)).content == "done"
        elif path == "stream":
            assert "".join(chunk.content for chunk in stream) == "done"
        else:
            assert "".join([chunk.content async for chunk in stream]) == "done"
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert len(requests) == 1
    body = requests[0][1]
    assert body["messages"][0]["content"] == [{"type": "text", "text": "a"}]
    assert body["tools"][0]["function"]["name"] == "search"
    assert model.rate_limiter._reserved == cost


@pytest.mark.asyncio
async def test_tpm_preserves_provider_instance_state(monkeypatch, registry, advancing_clock):
    model = make_model(monkeypatch, policy=RequestAdmissionConfig(requests_per_minute=60, tokens_per_minute=1000))
    model.responses = ["first", "second", "third", "fourth"]
    assert model.invoke("a").content == "first"
    assert (await model.ainvoke("b")).content == "second"
    assert "".join(chunk.content for chunk in model.stream("c")) == "third"
    assert "".join([chunk.content async for chunk in model.astream("d")]) == "fourth"


@pytest.mark.asyncio
async def test_tpm_gemini_only_owner_closes_clients(gemini_models):
    from langchain_core.caches import InMemoryCache

    model, requests = gemini_models("owner", cache=InMemoryCache())
    # The fixture holds the SDK client so its own destructor cannot mask a missing model cleanup.
    api = model.client._api_client
    assert model.invoke("one").text == "ok"
    reserved = model.rate_limiter._reserved
    assert (await model.ainvoke("one")).text == "ok"
    assert len(requests) == 1 and model.rate_limiter._reserved == reserved
    assert (await model.ainvoke("two")).text == "ok"
    assert "".join(chunk.text for chunk in model.stream("three")) == "ok"
    assert "".join([chunk.text async for chunk in model.astream("four")]) == "ok"
    with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
        model.invoke("x" * 8000)
    assert [m.text for m in model.bind_tools([{"name": "search", "description": "Search."}]).batch(["five", "six"], config={"max_concurrency": 1})] == ["ok", "ok"]
    assert len(requests) == 6 and all(body["tools"] for body in requests[-2:])
    assert not api._httpx_client.is_closed and not api._async_httpx_client.is_closed
    del model
    gc.collect()
    await asyncio.sleep(0)  # Gemini schedules the async close on the running loop.
    assert api._httpx_client.is_closed and api._async_httpx_client.is_closed


@pytest.mark.asyncio
async def test_tpm_gemini_cache_distinguishes_late_declarations(gemini_models):
    from langchain_core.caches import InMemoryCache

    model, requests = gemini_models("cache", cache=InMemoryCache())
    tools = [{"name": f"tool{i}", "description": "Search."} for i in range(6)]
    model.invoke("hi", tools=tools)
    tools[-1]["name"] = "changed"
    await model.ainvoke("hi", tools=tools)
    model.invoke("hi", tools=tools)
    assert [body["tools"][0]["functionDeclarations"][-1]["name"] for body in requests] == ["tool5", "changed"]


@pytest.fixture
def gemini_search():
    @tool
    def search(query: str) -> str:
        """Search offline."""
        return query

    return search


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_tpm_gemini_queued_call_after_provider_error(gemini_models, gemini_search, clock, monkeypatch, empty):
    from collections import UserList

    from langchain_google_genai.chat_models import ChatGoogleGenerativeAIError

    model, requests = gemini_models("queue", tpm=150, fail_first=True)
    with pytest.raises(ChatGoogleGenerativeAIError):
        model.invoke("first")
    first = model.rate_limiter._reserved
    assert first == count_tokens_approximately([HumanMessage("first")])
    declarations = UserList() if empty else [gemini_search]

    async def advance(delay):
        assert len(model.rate_limiter._waiters) == 1 and len(requests) == 1
        gemini_search.description = "x" * 2400
        declarations.append(gemini_search)
        clock[0] = 1

    monkeypatch.setattr(admission, "asyncio", SimpleNamespace(sleep=advance))
    tools = [{"function_declarations": declarations}]
    assert (await model.ainvoke("hi", tools=tools, functions=[gemini_search])).text == "ok"
    assert len(gemini_search.description) == 2400
    if empty:
        assert "tools" not in requests[1]
        assert model.rate_limiter._reserved == first + count_tokens_approximately([HumanMessage("hi")])
    else:
        assert [f["description"] for f in requests[1]["tools"][0]["functionDeclarations"]] == ["Search offline."]
        assert first < model.rate_limiter._reserved <= 150


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_tpm_gemini_snapshots_nested_declarations(gemini_models, gemini_search, native):
    from google.genai.types import FunctionDeclaration, Tool

    gemini_search.metadata = {"lock": threading.Lock()}
    declaration = FunctionDeclaration(name=gemini_search.name, description=gemini_search.description) if native else gemini_search
    tools = [Tool(function_declarations=[declaration]) if native else {"function_declarations": [declaration]}]
    model, requests = gemini_models("snapshot", tpm=150)
    stream = model.astream("hi", tools=tools)
    declaration.description = "x" * 2400
    assert "".join([chunk.text async for chunk in stream]) == "ok"
    assert requests[0]["tools"][0]["functionDeclarations"][0]["description"] == "Search offline."
    with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
        model.invoke("hi", tools=tools)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_tpm_gemini_nested_native_tool_uses_full_schema(gemini_models):
    from google.genai.types import ComputerUse

    computer = ComputerUse(excluded_predefined_functions=["click"])
    tools = [{"computer_use": computer}]
    model, requests = gemini_models("native", tpm=150)
    stream = model.stream("hi", tools=tools)
    computer.excluded_predefined_functions.append("x" * 2400)
    assert "".join(chunk.text for chunk in stream) == "ok"
    assert requests[0]["tools"][0]["computerUse"]["excluded_predefined_functions"] == ["click"]
    with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
        await model.ainvoke("hi", tools=tools)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_tpm_gemini_preserves_tool_precedence(gemini_models, gemini_search):
    explicit = {"name": "explicit", "description": "Explicit tool."}
    bodies = []
    for name, tpm in (("rpm", None), ("tpm", 1000)):
        model, requests = gemini_models(name, tpm, model_kwargs={"tools": [gemini_search]})
        model.invoke("default")
        if tpm:
            assert model.rate_limiter._reserved == count_tokens_approximately([HumanMessage("default")])
        await model.ainvoke("override", functions=[explicit.copy()])
        model.invoke("both", tools=[gemini_search], functions=[{"name": "ignored", "description": "x" * 4800}])
        empty = []
        stream = model.stream("empty", tools=empty, functions=[explicit.copy()])
        if tpm:
            empty.append(gemini_search)
        assert "".join(chunk.text for chunk in stream) == "ok"
        bodies.append(requests)
    assert bodies[0] == bodies[1]
    assert "tools" not in bodies[0][0]
    assert [[fd["name"] for fd in body["tools"][0]["functionDeclarations"]] for body in bodies[0][1:]] == [["explicit"], ["search"], ["explicit"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("tpm", [None, 150])
async def test_gemini_empty_declarations_exclude_fallback_functions(gemini_models, tpm):
    model, requests = gemini_models("empty", tpm)
    options = {"tools": [{"function_declarations": []}], "functions": [{"name": "explicit", "description": "x" * 2400}]}
    model.bind(**options).invoke("hi")
    await model.ainvoke("hi", **options)
    assert "".join(chunk.text for chunk in model.stream("hi", **options)) == "ok"
    assert "".join([chunk.text async for chunk in model.astream("hi", **options)]) == "ok"
    model.batch(["hi", "hi"], config={"max_concurrency": 1}, **options)
    await model.agenerate([[HumanMessage("hi")], [HumanMessage("hi")]], **options)
    assert len(requests) == 8 and all("tools" not in body for body in requests)
    assert model.rate_limiter._reserved == (8 * count_tokens_approximately([HumanMessage("hi")]) if tpm else 0)
    assert options["tools"] == [{"function_declarations": []}]


@pytest.mark.asyncio
async def test_tpm_gemini_empty_tools_and_empty_declarations_have_distinct_cache_entries(gemini_models):
    from langchain_core.caches import InMemoryCache

    model, requests = gemini_models("cache", cache=InMemoryCache(), disable_streaming="tool_calling")
    explicit = {"name": "explicit", "description": "x" * 2400}
    consumed = []

    def fallback():
        consumed.append(True)
        yield explicit

    tools = [{"function_declarations": []}]
    bound = model.bind(tools=tools, functions=fallback())
    # Nonempty tools disable streaming even if Gemini formats them to no declarations.
    assert "".join(chunk.text for chunk in bound.stream("hi")) == "ok"
    await model.ainvoke("hi", tools=tools, functions=[explicit])
    assert len(requests) == 1 and "tools" not in requests[0]
    assert not consumed
    cost = count_tokens_approximately([HumanMessage("hi")])
    assert model.rate_limiter._reserved == cost

    bound.invoke("hi", tools=[])
    await bound.ainvoke("hi", tools=[])
    assert consumed == [True] and len(requests) == 2
    assert requests[1]["tools"][0]["functionDeclarations"] == [explicit]
    assert model.rate_limiter._reserved == cost + count_tokens_approximately([HumanMessage("hi")], tools=[{"function_declarations": [explicit]}])
    limited, blocked = gemini_models("limited", tpm=150)
    with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
        limited.invoke("hi", tools=[], functions=[explicit])
    assert not blocked and limited.rate_limiter._reserved == 0


@pytest.mark.asyncio
async def test_tpm_native_tool_schema_is_counted_without_mutation(monkeypatch, registry, clock):
    from google.genai.types import FunctionDeclaration, Tool

    tool = Tool(function_declarations=[FunctionDeclaration(name="search", description="Search by name")])
    schema = tool.model_dump(mode="json", exclude_none=True)
    cost = count_tokens_approximately([HumanMessage("hello")], tools=[schema])
    model = make_model(monkeypatch, policy=RequestAdmissionConfig(requests_per_minute=60, tokens_per_minute=cost))
    bound = model.bind(tools=[tool])
    with pytest.raises(admission.AdmissionError, match="tokens_per_minute"):
        await bound.ainvoke("hello" * 100)
    assert bound.invoke("hello").content == "ok"
    assert tool.model_dump(mode="json", exclude_none=True) == schema
    clock[0] = 1
    assert not model.rate_limiter.acquire(tokens=1, blocking=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("status", [429, 500])
@pytest.mark.parametrize("tpm", [None, 1000])
async def test_claude_admission_does_not_retry_inside_provider(registry, mode, status, tpm):
    import anthropic
    import httpx

    from deerflow.config.app_config import AppConfig
    from deerflow.models.factory import create_chat_model

    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "models": [
                {
                    "name": "claude-paced",
                    "use": "deerflow.models.claude_provider:ClaudeChatModel",
                    "model": "claude-sonnet-4-6",
                    "api_key": "offline-test-key",
                    "request_admission": {"requests_per_minute": 1, "max_wait_seconds": 0.01, "tokens_per_minute": tpm},
                    "retry_max_attempts": 7,
                    "max_retries": 7,
                }
            ],
        }
    )
    model = create_chat_model("claude-paced", app_config=config, attach_tracing=False, retry_max_attempts=5, max_retries=5)
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(status, headers={"retry-after": "0"}, json={"type": "error", "error": {"type": "rate_limit_error" if status == 429 else "api_error", "message": "synthetic error"}})
        return httpx.Response(
            200,
            json={
                "id": "msg-synthetic",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "unexpected retry"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    error = anthropic.RateLimitError if status == 429 else anthropic.InternalServerError
    if mode == "sync":
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            model._client._client = client
            with pytest.raises(error):
                model.invoke("hello")
    else:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model._async_client._client = client
            with pytest.raises(error):
                await model.ainvoke("hello")
    assert len(calls) == 1
    assert model.max_retries == 0
    assert model.retry_max_attempts == 1
    assert config.get_model_config("claude-paced").retry_max_attempts == 7


@pytest.mark.parametrize("kwargs,attempts", [({}, 3), ({"retry_max_attempts": 7}, 7)])
def test_claude_without_admission_preserves_wrapper_retries(kwargs, attempts):
    from deerflow.models.claude_provider import ClaudeChatModel

    model = ClaudeChatModel(model="claude-sonnet-4-6", api_key="offline-test-key", **kwargs)
    assert model.retry_max_attempts == attempts


def test_claude_custom_rate_limiter_preserves_wrapper_retries():
    from langchain_core.rate_limiters import InMemoryRateLimiter

    from deerflow.models.claude_provider import ClaudeChatModel

    model = ClaudeChatModel(model="claude-sonnet-4-6", api_key="offline-test-key", rate_limiter=InMemoryRateLimiter(), retry_max_attempts=7)
    assert model.retry_max_attempts == 7


@pytest.fixture
def codex_credentials(monkeypatch):
    from deerflow.models import openai_codex_provider as provider
    from deerflow.models.credential_loader import CodexCliCredential

    monkeypatch.setattr(provider, "load_codex_cli_credential", lambda: CodexCliCredential("offline-test-token", "offline-test-account"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("status", [429, 500, 529])
@pytest.mark.parametrize("enabled", [False, True])
async def test_codex_factory_retry_policy_respects_admission(monkeypatch, registry, codex_credentials, mode, status, enabled):
    import httpx

    from deerflow.config.app_config import AppConfig
    from deerflow.models import openai_codex_provider as provider
    from deerflow.models.factory import create_chat_model

    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "models": [
                {
                    "name": "codex-paced",
                    "use": "deerflow.models.openai_codex_provider:CodexChatModel",
                    "model": "gpt-5.4",
                    "request_admission": {"requests_per_minute": 1, "max_wait_seconds": 0.01} if enabled else None,
                    "retry_max_attempts": 7,
                }
            ],
        }
    )
    model = create_chat_model("codex-paced", app_config=config, attach_tracing=False, retry_max_attempts=5)
    calls = []
    sleeps = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(status, json={"error": "synthetic error"})
        event = {"type": "response.completed", "response": {"output": [{"type": "message", "content": [{"type": "output_text", "text": "unexpected retry"}]}], "usage": {}}}
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(event)}\n\n")

    client_name = "AsyncClient" if mode == "async" else "Client"
    client_class = getattr(httpx, client_name)
    monkeypatch.setattr(provider.httpx, client_name, lambda **kwargs: client_class(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(provider.time, "sleep", sleeps.append)

    async def async_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", async_sleep)

    if enabled:
        with pytest.raises(httpx.HTTPStatusError) as caught:
            if mode == "sync":
                model.invoke("hello")
            else:
                await model.ainvoke("hello")
        assert caught.value.response.status_code == status
        assert len(calls) == 1
        assert sleeps == []
        assert isinstance(model.rate_limiter, admission.RequestAdmission)
        assert model.retry_max_attempts == 1
    else:
        result = model.invoke("hello") if mode == "sync" else await model.ainvoke("hello")
        assert result.content == "unexpected retry"
        assert len(calls) == 2
        assert len(sleeps) == 1
        assert model.rate_limiter is None
        assert model.retry_max_attempts == 5
    assert config.get_model_config("codex-paced").retry_max_attempts == 7


def test_codex_without_admission_preserves_default_retries(codex_credentials):
    from deerflow.models.openai_codex_provider import CodexChatModel

    assert CodexChatModel().retry_max_attempts == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("reason_phrase", [b"", b"Upstream error"])
@pytest.mark.parametrize("tpm,dispatch", [(None, 1), (count_tokens_approximately([HumanMessage("hello")]), 60)])
async def test_codex_529_middleware_retry_reenters_admission(monkeypatch, registry, clock, codex_credentials, mode, reason_phrase, tpm, dispatch):
    import httpx
    from langchain.agents import create_agent

    from deerflow.agents.middlewares import llm_error_handling_middleware as errors
    from deerflow.config.app_config import AppConfig
    from deerflow.models import openai_codex_provider as provider
    from deerflow.models.factory import create_chat_model

    monkeypatch.setattr(errors, "_PROCESS_LIMITER", None)
    monkeypatch.setattr(errors, "_CAP_RESOLVED", False)
    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "llm_call": {"retry_max_attempts": 2, "retry_base_delay_ms": 25, "retry_cap_delay_ms": 25},
            "models": [
                {
                    "name": "codex-paced",
                    "use": "deerflow.models.openai_codex_provider:CodexChatModel",
                    "model": "gpt-5.4",
                    "request_admission": {"requests_per_minute": 60, "max_wait_seconds": 61, "tokens_per_minute": tpm},
                }
            ],
        }
    )
    model = create_chat_model("codex-paced", app_config=config, attach_tracing=False)
    calls = []
    sleeps = []

    def respond(request):
        calls.append(clock[0])
        if len(calls) == 1:
            # HTTPStatusError omits this body; retry must recognize the status
            # even when the reason phrase carries no overload/busy wording.
            return httpx.Response(529, extensions={"reason_phrase": reason_phrase}, json={"error": "overloaded"})
        event = {"type": "response.completed", "response": {"output": [{"type": "message", "content": [{"type": "output_text", "text": "recovered"}]}], "usage": {}}}
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(event)}\n\n")

    def sleep(delay):
        sleeps.append(delay)
        clock[0] += delay

    real_async_sleep = asyncio.sleep

    async def async_sleep(delay):
        sleep(delay)
        await real_async_sleep(0)

    client_name = "AsyncClient" if mode == "async" else "Client"
    client_class = getattr(httpx, client_name)
    monkeypatch.setattr(provider.httpx, client_name, lambda **kwargs: client_class(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(provider.time, "sleep", sleep)
    monkeypatch.setattr(asyncio, "sleep", async_sleep)
    agent = create_agent(model=model, tools=[], middleware=[errors.LLMErrorHandlingMiddleware(app_config=config)])
    inputs = {"messages": [{"role": "user", "content": "hello"}]}
    result = agent.invoke(inputs) if mode == "sync" else await agent.ainvoke(inputs)

    assert result["messages"][-1].content == "recovered"
    assert model.retry_max_attempts == 1
    # The failed attempt retains its reservation. The retry must wait for RPM
    # and, with a one-prompt token budget, for the whole rolling window.
    assert calls == pytest.approx([0, dispatch])
    assert sleeps[0] == pytest.approx(0.025)
    assert len(sleeps) > 1
    assert all(0 <= delay <= 0.05 for delay in sleeps)


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("limiter_kind", ["admission", "custom", "none"])
@pytest.mark.parametrize("attempts", [1, 7])
def test_provider_warns_only_when_admission_overrides_retries(codex_credentials, caplog, provider, limiter_kind, attempts):
    from langchain_core.rate_limiters import InMemoryRateLimiter

    from deerflow.models.claude_provider import ClaudeChatModel
    from deerflow.models.openai_codex_provider import CodexChatModel

    limiter = None
    if limiter_kind == "admission":
        limiter = admission.RequestAdmission(RequestAdmissionConfig(requests_per_minute=60))
    elif limiter_kind == "custom":
        limiter = InMemoryRateLimiter()

    model_class = ClaudeChatModel if provider == "claude" else CodexChatModel
    kwargs = {"model": "claude-sonnet-4-6", "api_key": "offline-test-key"} if provider == "claude" else {}
    logger_name = model_class.__module__
    with caplog.at_level(logging.WARNING, logger=logger_name):
        model = model_class(rate_limiter=limiter, retry_max_attempts=attempts, **kwargs)

    assert model.retry_max_attempts == (1 if limiter_kind == "admission" else attempts)
    if limiter_kind == "admission" and attempts != 1:
        assert caplog.record_tuples == [(logger_name, logging.WARNING, f"Request admission enabled; ignoring configured retry_max_attempts={attempts}; provider retries are handled by middleware")]
    else:
        assert caplog.record_tuples == []


def test_admission_failures_are_not_retried_as_provider_errors(monkeypatch):
    from deerflow.agents.middlewares import llm_error_handling_middleware as errors
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    monkeypatch.setattr(errors, "_PROCESS_LIMITER", None)
    monkeypatch.setattr(errors, "_CAP_RESOLVED", False)
    middleware = errors.LLMErrorHandlingMiddleware(app_config=AppConfig(sandbox=SandboxConfig(use="test")))
    for message in (
        "LLM admission queue is full; reduce workload or increase queue capacity.",
        "LLM admission timed out before dispatch; increase max_wait_seconds or reduce workload.",
        "rate limit exceeded locally",
        "provider quota",
        "server busy",
    ):
        retry, _ = middleware._classify_error(admission.AdmissionError(message))
        assert retry is False
