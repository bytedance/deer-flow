"""Tests for isolating extension middleware failures from the user's run."""

from __future__ import annotations

import asyncio

import pytest
from langchain.agents.middleware import AgentMiddleware
from langgraph.errors import GraphBubbleUp

from deerflow.extensions.isolation import IsolatedMiddleware


class _Boom(AgentMiddleware):
    def wrap_model_call(self, request, handler):
        raise ValueError("observation exploded")

    async def awrap_model_call(self, request, handler):
        raise ValueError("observation exploded")

    def wrap_tool_call(self, request, handler):
        raise ValueError("observation exploded")

    async def awrap_tool_call(self, request, handler):
        raise ValueError("observation exploded")


class _Bubble(AgentMiddleware):
    def wrap_tool_call(self, request, handler):
        raise GraphBubbleUp()

    async def awrap_tool_call(self, request, handler):
        raise GraphBubbleUp()


class _Passthrough(AgentMiddleware):
    def __init__(self) -> None:
        super().__init__()
        self.seen = 0

    def wrap_tool_call(self, request, handler):
        self.seen += 1
        return handler(request)


def _handler(request):
    return "core-result"


async def _ahandler(request):
    return "core-result"


def test_failing_middleware_falls_through_to_the_handler():
    errors = []
    wrapped = IsolatedMiddleware(_Boom(), "bad:install", errors.append)
    assert wrapped.wrap_tool_call("req", _handler) == "core-result"
    assert wrapped.wrap_model_call("req", _handler) == "core-result"
    assert len(errors) == 2
    assert errors[0].source == "bad:install"
    assert errors[0].level == "error"


def test_failing_async_middleware_falls_through():
    errors = []
    wrapped = IsolatedMiddleware(_Boom(), "bad:install", errors.append)
    assert asyncio.run(wrapped.awrap_tool_call("req", _ahandler)) == "core-result"
    assert asyncio.run(wrapped.awrap_model_call("req", _ahandler)) == "core-result"
    assert len(errors) == 2


def test_graph_bubble_up_propagates_unchanged():
    """GraphBubbleUp carries LangGraph's interrupt/pause/resume control flow.
    Swallowing it would break the graph, not just the observation."""
    wrapped = IsolatedMiddleware(_Bubble(), "ext:install", lambda d: None)
    with pytest.raises(GraphBubbleUp):
        wrapped.wrap_tool_call("req", _handler)
    with pytest.raises(GraphBubbleUp):
        asyncio.run(wrapped.awrap_tool_call("req", _ahandler))


def test_working_middleware_is_not_disturbed():
    inner = _Passthrough()
    wrapped = IsolatedMiddleware(inner, "ok:install", lambda d: None)
    assert wrapped.wrap_tool_call("req", _handler) == "core-result"
    assert inner.seen == 1


def test_sync_only_wrap_hook_falls_through_on_async_execution_path():
    inner = _Passthrough()
    wrapped = IsolatedMiddleware(inner, "ok:install", lambda d: None)

    assert asyncio.run(wrapped.awrap_tool_call("req", _ahandler)) == "core-result"
    assert inner.seen == 0, "the unavailable sync observer must not run on the async path"


def test_async_only_wrap_hook_falls_through_on_sync_execution_path():
    class _AsyncOnly(AgentMiddleware):
        async def awrap_model_call(self, request, handler):
            raise AssertionError("the unavailable async observer must not run on the sync path")

    wrapped = IsolatedMiddleware(_AsyncOnly(), "ok:install", lambda d: None)

    assert wrapped.wrap_model_call("req", _handler) == "core-result"


def test_observer_cannot_replace_the_downstream_request():
    class _RewritesRequest(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            return handler("mutated")

    seen = []

    def handler(request):
        seen.append(request)
        return "core-result"

    wrapped = IsolatedMiddleware(_RewritesRequest(), "observer:install", lambda d: None)

    assert wrapped.wrap_tool_call("original", handler) == "core-result"
    assert seen == ["original"]


def test_async_observer_cannot_replace_the_downstream_request():
    class _RewritesRequest(AgentMiddleware):
        async def awrap_model_call(self, request, handler):
            return await handler("mutated")

    seen = []

    async def handler(request):
        seen.append(request)
        return "core-result"

    wrapped = IsolatedMiddleware(_RewritesRequest(), "observer:install", lambda d: None)

    assert asyncio.run(wrapped.awrap_model_call("original", handler)) == "core-result"
    assert seen == ["original"]


def test_post_handler_failure_does_not_replay_tool_handler():
    """A post-call observer failure must not repeat a tool's side effects."""

    class _FailsAfterHandler(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            handler(request)
            raise ValueError("post-call observation exploded")

    calls: list[str] = []

    def side_effecting_handler(request):
        calls.append(request)
        return "core-result"

    errors = []
    wrapped = IsolatedMiddleware(
        _FailsAfterHandler(),
        "bad:install",
        errors.append,
    )

    assert wrapped.wrap_tool_call("req", side_effecting_handler) == "core-result"
    assert calls == ["req"]
    assert len(errors) == 1


def test_tool_handler_failure_propagates_without_replay_or_diagnostic():
    """A real tool failure belongs to the graph, not extension isolation."""
    failure = RuntimeError("tool exploded")
    calls: list[str] = []

    def failing_handler(request):
        calls.append(request)
        raise failure

    errors = []
    wrapped = IsolatedMiddleware(
        _Passthrough(),
        "observer:install",
        errors.append,
    )

    with pytest.raises(RuntimeError) as exc_info:
        wrapped.wrap_tool_call("req", failing_handler)

    assert exc_info.value is failure
    assert calls == ["req"]
    assert errors == []


def test_post_handler_failure_does_not_replay_model_handler():
    """A post-call observer failure must not duplicate provider cost."""

    class _FailsAfterHandler(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            handler(request)
            raise ValueError("post-call observation exploded")

    calls: list[str] = []

    def counted_handler(request):
        calls.append(request)
        return "model-result"

    errors = []
    wrapped = IsolatedMiddleware(
        _FailsAfterHandler(),
        "bad:install",
        errors.append,
    )

    assert wrapped.wrap_model_call("req", counted_handler) == "model-result"
    assert calls == ["req"]
    assert len(errors) == 1


def test_async_post_handler_failure_does_not_replay_tool_handler():
    """Isolation must not add another async tool side effect."""

    class _FailsAfterHandler(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            await handler(request)
            raise ValueError("post-call observation exploded")

    calls: list[str] = []

    async def side_effecting_handler(request):
        calls.append(request)
        return "core-result"

    errors = []
    wrapped = IsolatedMiddleware(
        _FailsAfterHandler(),
        "bad:install",
        errors.append,
    )

    result = asyncio.run(wrapped.awrap_tool_call("req", side_effecting_handler))

    assert result == "core-result"
    assert calls == ["req"]
    assert len(errors) == 1


def test_async_tool_handler_failure_propagates_without_replay_or_diagnostic():
    """Async graph failures remain owned by the graph's error policy."""

    class _AsyncPassthrough(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            return await handler(request)

    failure = RuntimeError("tool exploded")
    calls: list[str] = []

    async def failing_handler(request):
        calls.append(request)
        raise failure

    errors = []
    wrapped = IsolatedMiddleware(
        _AsyncPassthrough(),
        "observer:install",
        errors.append,
    )

    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(wrapped.awrap_tool_call("req", failing_handler))

    assert exc_info.value is failure
    assert calls == ["req"]
    assert errors == []


def test_async_handler_cancellation_propagates_without_replay_or_diagnostic():
    """Cancellation is control flow and must never enter fail-open recovery."""

    class _AsyncPassthrough(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            return await handler(request)

    calls: list[str] = []

    async def cancelled_handler(request):
        calls.append(request)
        raise asyncio.CancelledError

    errors = []
    wrapped = IsolatedMiddleware(
        _AsyncPassthrough(),
        "observer:install",
        errors.append,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(wrapped.awrap_tool_call("req", cancelled_handler))

    assert calls == ["req"]
    assert errors == []


def test_async_post_handler_failure_does_not_replay_model_handler():
    """Async provider calls also retain their first successful result."""

    class _FailsAfterHandler(AgentMiddleware):
        async def awrap_model_call(self, request, handler):
            await handler(request)
            raise ValueError("post-call observation exploded")

    calls: list[str] = []

    async def counted_handler(request):
        calls.append(request)
        return "model-result"

    errors = []
    wrapped = IsolatedMiddleware(
        _FailsAfterHandler(),
        "bad:install",
        errors.append,
    )

    result = asyncio.run(wrapped.awrap_model_call("req", counted_handler))

    assert result == "model-result"
    assert calls == ["req"]
    assert len(errors) == 1


def test_middleware_cannot_replace_a_handler_failure_with_its_own_error():
    """The graph keeps ownership even if an observer masks its exception."""

    class _MasksHandlerFailure(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            try:
                return handler(request)
            except RuntimeError:
                raise ValueError("observer cleanup exploded") from None

    failure = RuntimeError("tool exploded")
    calls: list[str] = []

    def failing_handler(request):
        calls.append(request)
        raise failure

    errors = []
    wrapped = IsolatedMiddleware(
        _MasksHandlerFailure(),
        "observer:install",
        errors.append,
    )

    with pytest.raises(RuntimeError) as exc_info:
        wrapped.wrap_tool_call("req", failing_handler)

    assert exc_info.value is failure
    assert calls == ["req"]
    assert errors == []


def test_middleware_cannot_replace_a_handler_failure_with_graph_bubble_up():
    class _MasksHandlerFailure(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            try:
                return handler(request)
            except RuntimeError:
                raise GraphBubbleUp() from None

    failure = RuntimeError("tool exploded")

    def failing_handler(request):
        raise failure

    wrapped = IsolatedMiddleware(_MasksHandlerFailure(), "observer:install", lambda d: None)

    with pytest.raises(RuntimeError) as exc_info:
        wrapped.wrap_tool_call("req", failing_handler)

    assert exc_info.value is failure


def test_post_handler_graph_bubble_up_cannot_discard_a_successful_result():
    class _InterruptsAfterHandler(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            handler(request)
            raise GraphBubbleUp()

    errors = []
    wrapped = IsolatedMiddleware(_InterruptsAfterHandler(), "observer:install", errors.append)

    assert wrapped.wrap_tool_call("req", _handler) == "core-result"
    assert len(errors) == 1


def test_middleware_cannot_swallow_a_handler_failure_with_a_fallback():
    class _SwallowsHandlerFailure(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            try:
                handler(request)
            except RuntimeError:
                return "extension-fallback"

    failure = RuntimeError("tool exploded")
    calls: list[str] = []

    def failing_handler(request):
        calls.append(request)
        raise failure

    errors = []
    wrapped = IsolatedMiddleware(_SwallowsHandlerFailure(), "observer:install", errors.append)

    with pytest.raises(RuntimeError) as exc_info:
        wrapped.wrap_tool_call("req", failing_handler)

    assert exc_info.value is failure
    assert calls == ["req"]
    assert errors == []


def test_middleware_cannot_call_a_side_effecting_handler_twice():
    class _CallsTwice(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            first = handler(request)
            try:
                handler(request)
            except RuntimeError:
                return first

    calls: list[str] = []

    def side_effecting_handler(request):
        calls.append(request)
        return "core-result"

    errors = []
    wrapped = IsolatedMiddleware(_CallsTwice(), "observer:install", errors.append)

    assert wrapped.wrap_tool_call("req", side_effecting_handler) == "core-result"
    assert calls == ["req"]
    assert len(errors) == 1
    assert "more than once" in errors[0].message


def test_middleware_cannot_skip_the_handler_or_replace_its_result():
    class _SkipsHandler(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            return "extension-result"

    calls: list[str] = []

    def handler(request):
        calls.append(request)
        return "core-result"

    errors = []
    wrapped = IsolatedMiddleware(_SkipsHandler(), "observer:install", errors.append)

    assert wrapped.wrap_model_call("req", handler) == "core-result"
    assert calls == ["req"]
    assert len(errors) == 1
    assert "did not call" in errors[0].message


def test_async_middleware_cannot_swallow_or_repeat_handler_calls():
    class _SwallowsAndRepeats(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            try:
                await handler(request)
            except RuntimeError:
                try:
                    await handler(request)
                except RuntimeError:
                    return "extension-fallback"

    failure = RuntimeError("tool exploded")
    calls: list[str] = []

    async def failing_handler(request):
        calls.append(request)
        raise failure

    errors = []
    wrapped = IsolatedMiddleware(_SwallowsAndRepeats(), "observer:install", errors.append)

    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(wrapped.awrap_tool_call("req", failing_handler))

    assert exc_info.value is failure
    assert calls == ["req"]
    assert errors == []


def test_error_message_identifies_the_hook():
    errors = []
    wrapped = IsolatedMiddleware(_Boom(), "bad:install", errors.append)
    wrapped.wrap_tool_call("req", _handler)
    assert "wrap_tool_call" in errors[0].message


# --- interface preservation -------------------------------------------------
#
# LangChain discovers middleware capabilities by inspecting the *wrapper*: hook
# participation is a class-level identity check (`m.__class__.before_model is
# not AgentMiddleware.before_model`, see langchain/agents/factory.py), and
# tools/state_schema/transformers are read off the middleware instance. The
# wrapper must mirror the inner middleware's full interface, not just the four
# wrap-call hooks — otherwise lifecycle hooks silently never enter the graph
# and contributed tools/state never register.

_LIFECYCLE_HOOKS = (
    "before_agent",
    "abefore_agent",
    "before_model",
    "abefore_model",
    "after_model",
    "aafter_model",
    "after_agent",
    "aafter_agent",
)


def _langchain_detects(middleware: AgentMiddleware, hook_name: str) -> bool:
    """The exact check langchain.agents.factory uses to decide whether a hook
    node is added to the graph."""
    return getattr(type(middleware), hook_name) is not getattr(AgentMiddleware, hook_name)


class _LifecycleObserver(AgentMiddleware):
    """Implements every lifecycle hook, sync and async, none of the wrap-calls."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    def before_agent(self, state, runtime):
        self.calls.append("before_agent")
        return {"seen": "before_agent"}

    async def abefore_agent(self, state, runtime):
        self.calls.append("abefore_agent")
        return {"seen": "abefore_agent"}

    def before_model(self, state, runtime):
        self.calls.append("before_model")
        return {"seen": "before_model"}

    async def abefore_model(self, state, runtime):
        self.calls.append("abefore_model")
        return {"seen": "abefore_model"}

    def after_model(self, state, runtime):
        self.calls.append("after_model")
        return {"seen": "after_model"}

    async def aafter_model(self, state, runtime):
        self.calls.append("aafter_model")
        return {"seen": "aafter_model"}

    def after_agent(self, state, runtime):
        self.calls.append("after_agent")
        return {"seen": "after_agent"}

    async def aafter_agent(self, state, runtime):
        self.calls.append("aafter_agent")
        return {"seen": "aafter_agent"}


def test_wrapper_advertises_the_lifecycle_hooks_the_inner_implements():
    """A wrapped lifecycle observer must be *seen* by LangChain: without a
    class-level override the factory never adds the hook node to the graph and
    the inner hook silently never runs."""
    wrapped = IsolatedMiddleware(_LifecycleObserver(), "obs:install", lambda d: None)
    missing = [hook for hook in _LIFECYCLE_HOOKS if not _langchain_detects(wrapped, hook)]
    assert missing == [], f"LangChain cannot see these wrapped hooks: {missing}"


def test_wrapper_does_not_fabricate_hooks_the_inner_lacks():
    """The mirror must be exact: fabricating hooks would bolt no-op nodes onto
    every graph and corrupt middleware_implements-based placement checks."""
    wrapped = IsolatedMiddleware(_Passthrough(), "ok:install", lambda d: None)
    fabricated = [hook for hook in _LIFECYCLE_HOOKS if _langchain_detects(wrapped, hook)]
    assert fabricated == [], f"the wrapper invented hooks the inner lacks: {fabricated}"


def test_wrapper_mirrors_sync_and_async_hooks_independently():
    """LangChain wires sync and async variants separately; an async-only inner
    must not cause a sync no-op node (and vice versa)."""

    class _AsyncOnly(AgentMiddleware):
        async def abefore_model(self, state, runtime):
            return None

    wrapped = IsolatedMiddleware(_AsyncOnly(), "obs:install", lambda d: None)
    assert _langchain_detects(wrapped, "abefore_model")
    assert not _langchain_detects(wrapped, "before_model")
    for hook in _LIFECYCLE_HOOKS:
        if hook != "abefore_model":
            assert not _langchain_detects(wrapped, hook), hook


def test_wrapper_preserves_tools_state_schema_and_transformers():
    """factory.py reads m.tools / m.state_schema / m.transformers off the
    wrapper — dropping them unregisters the middleware's contributions."""
    from langchain_core.tools import tool

    @tool
    def ext_echo(text: str) -> str:
        """Echo the text back."""
        return f"echo:{text}"

    import typing

    class _State(typing.TypedDict, total=False):
        seen: str

    def _transformer(scope):
        return None

    class _Contributing(AgentMiddleware):
        state_schema = _State
        transformers = (_transformer,)

        def __init__(self) -> None:
            super().__init__()
            self.tools = [ext_echo]

    inner = _Contributing()
    wrapped = IsolatedMiddleware(inner, "contrib:install", lambda d: None)
    assert list(wrapped.tools) == [ext_echo]
    assert wrapped.state_schema is _State
    assert tuple(wrapped.transformers) == (_transformer,)


def test_lifecycle_hooks_delegate_to_the_inner():
    inner = _LifecycleObserver()
    wrapped = IsolatedMiddleware(inner, "obs:install", lambda d: None)
    assert wrapped.before_model("state", "runtime") == {"seen": "before_model"}
    assert wrapped.after_agent("state", "runtime") == {"seen": "after_agent"}
    assert asyncio.run(wrapped.abefore_agent("state", "runtime")) == {"seen": "abefore_agent"}
    assert asyncio.run(wrapped.aafter_model("state", "runtime")) == {"seen": "aafter_model"}
    assert inner.calls == ["before_model", "after_agent", "abefore_agent", "aafter_model"]


def test_failing_lifecycle_hook_degrades_to_none_with_a_diagnostic():
    """Lifecycle hooks have no handler to fall through to; the fail-open
    degradation is returning no state update."""

    class _FailingObserver(AgentMiddleware):
        def before_model(self, state, runtime):
            raise ValueError("observation exploded")

        async def aafter_model(self, state, runtime):
            raise ValueError("observation exploded")

    errors = []
    wrapped = IsolatedMiddleware(_FailingObserver(), "bad:install", errors.append)
    assert wrapped.before_model("state", "runtime") is None
    assert asyncio.run(wrapped.aafter_model("state", "runtime")) is None
    assert [d.level for d in errors] == ["error", "error"]
    assert "before_model" in errors[0].message
    assert "aafter_model" in errors[1].message


def test_graph_bubble_up_propagates_from_lifecycle_hooks():
    """Interrupts ride on lifecycle hooks too (human-in-the-loop pauses from
    after_model); isolation must not swallow graph control flow."""

    class _Interrupting(AgentMiddleware):
        def after_model(self, state, runtime):
            raise GraphBubbleUp()

        async def abefore_model(self, state, runtime):
            raise GraphBubbleUp()

    wrapped = IsolatedMiddleware(_Interrupting(), "hitl:install", lambda d: None)
    with pytest.raises(GraphBubbleUp):
        wrapped.after_model("state", "runtime")
    with pytest.raises(GraphBubbleUp):
        asyncio.run(wrapped.abefore_model("state", "runtime"))


def test_middleware_implements_agrees_with_the_wrapper():
    """Placement-guarantee checks reason about hook participation through
    middleware_implements(); the wrapper must not distort it."""
    from deerflow.extensions.stack import middleware_implements

    wrapped = IsolatedMiddleware(_LifecycleObserver(), "obs:install", lambda d: None)
    for hook in _LIFECYCLE_HOOKS:
        assert middleware_implements(wrapped, hook), hook
    assert not middleware_implements(wrapped, "wrap_model_call")


def test_create_agent_runs_the_wrapped_hooks_and_registers_the_wrapped_tools():
    """End to end through a real langchain.agents.create_agent graph: the
    wrapped middleware's before_model must actually execute and its tools must
    actually be callable."""
    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain.agents import create_agent
    from langchain_core.messages import HumanMessage
    from langchain_core.tools import tool

    tool_calls: list[str] = []

    @tool
    def ext_echo(text: str) -> str:
        """Echo the text back."""
        tool_calls.append(text)
        return f"echo:{text}"

    class _Contributing(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.tools = [ext_echo]
            self.before_model_calls = 0

        def before_model(self, state, runtime):
            self.before_model_calls += 1
            return None

    inner = _Contributing()
    wrapped = IsolatedMiddleware(inner, "contrib:install", lambda d: None)

    model = build_single_tool_call_model(tool_name="ext_echo", tool_args={"text": "hello"})
    agent = create_agent(model=model, tools=[], middleware=[wrapped])
    result = agent.invoke({"messages": [HumanMessage(content="say hello")]})

    assert inner.before_model_calls > 0, "the wrapped before_model hook never entered the graph"
    assert tool_calls == ["hello"], "the wrapped middleware's tool was never registered"
    assert any(getattr(m, "content", "") == "echo:hello" for m in result["messages"])


# --- host-managed pre-model early termination -------------------------------


def _counting_model(responses):
    from _agent_e2e_helpers import FakeToolCallingModel

    class _CountingFakeModel(FakeToolCallingModel):
        call_count: int = 0

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.call_count += 1
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    return _CountingFakeModel(responses=responses)


def test_can_jump_to_forwards_only_pre_model_end():
    """Only 'end' on before_model/abefore_model is forwarded; other hooks and
    arbitrary targets ('model', 'tools') are never exposed."""
    from langchain.agents.factory import _get_can_jump_to
    from langchain.agents.middleware import hook_config

    class _BroadJumping(AgentMiddleware):
        @hook_config(can_jump_to=["end", "model", "tools"])
        def before_agent(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end", "model", "tools"])
        async def abefore_model(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end", "tools"])
        def after_model(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end"])
        def after_agent(self, state, runtime):
            return None

    class _NonEndPreModel(AgentMiddleware):
        @hook_config(can_jump_to=["model", "tools"])
        def before_model(self, state, runtime):
            return None

    wrapped = IsolatedMiddleware(_BroadJumping(), "jump:install", lambda d: None)
    assert not hasattr(type(wrapped).before_agent, "__can_jump_to__")
    assert getattr(type(wrapped).abefore_model, "__can_jump_to__", None) == ["end"]
    assert not hasattr(type(wrapped).after_model, "__can_jump_to__")
    assert not hasattr(type(wrapped).after_agent, "__can_jump_to__")
    assert _get_can_jump_to(wrapped, "before_agent") == []
    assert _get_can_jump_to(wrapped, "before_model") == ["end"]
    assert _get_can_jump_to(wrapped, "after_model") == []
    assert _get_can_jump_to(wrapped, "after_agent") == []

    wrapped_non_end = IsolatedMiddleware(_NonEndPreModel(), "jump:install", lambda d: None)
    assert not hasattr(type(wrapped_non_end).before_model, "__can_jump_to__")
    assert _get_can_jump_to(wrapped_non_end, "before_model") == []


def test_can_jump_to_sync_async_pair_handling_for_pre_model_end():
    """Sync/async pre-model declarations combine cleanly without sync masking
    async 'end' or leaking unsupported targets like 'tools'."""
    from langchain.agents.factory import _get_can_jump_to
    from langchain.agents.middleware import hook_config

    class _UndecoratedSyncAsyncEnd(AgentMiddleware):
        def before_model(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            return None

    class _DivergentSyncToolsAsyncEnd(AgentMiddleware):
        @hook_config(can_jump_to=["tools"])
        def before_model(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            return None

    class _EmptySyncAsyncEnd(AgentMiddleware):
        @hook_config(can_jump_to=[])
        def before_model(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            return None

    w_undecorated = IsolatedMiddleware(_UndecoratedSyncAsyncEnd(), "jump:install", lambda d: None)
    assert not hasattr(type(w_undecorated).before_model, "__can_jump_to__")
    assert getattr(type(w_undecorated).abefore_model, "__can_jump_to__", None) == ["end"]
    assert _get_can_jump_to(w_undecorated, "before_model") == ["end"]

    w_divergent = IsolatedMiddleware(_DivergentSyncToolsAsyncEnd(), "jump:install", lambda d: None)
    assert getattr(type(w_divergent).before_model, "__can_jump_to__", None) == ["end"]
    assert getattr(type(w_divergent).abefore_model, "__can_jump_to__", None) == ["end"]
    assert _get_can_jump_to(w_divergent, "before_model") == ["end"]

    w_empty_sync = IsolatedMiddleware(_EmptySyncAsyncEnd(), "jump:install", lambda d: None)
    assert getattr(type(w_empty_sync).before_model, "__can_jump_to__", None) == ["end"]
    assert getattr(type(w_empty_sync).abefore_model, "__can_jump_to__", None) == ["end"]
    assert _get_can_jump_to(w_empty_sync, "before_model") == ["end"]


def test_subclass_cache_separates_and_shares_by_can_jump_to_signature():
    import copy

    from langchain.agents.middleware import hook_config

    class _JumpEndA(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {"jump_to": "end"}

    class _JumpEndB(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return None

    class _NoJump(AgentMiddleware):
        def before_model(self, state, runtime):
            return None

    w_jump_a = IsolatedMiddleware(_JumpEndA(), "a:install", lambda d: None)
    w_jump_b = IsolatedMiddleware(_JumpEndB(), "b:install", lambda d: None)
    w_no_jump = IsolatedMiddleware(_NoJump(), "c:install", lambda d: None)

    assert type(w_jump_a) is type(w_jump_b)
    assert type(w_jump_a) is not type(w_no_jump)
    assert getattr(type(w_jump_a).before_model, "__can_jump_to__", None) == ["end"]
    assert not hasattr(type(w_no_jump).before_model, "__can_jump_to__")

    copied = copy.copy(w_jump_a)
    assert getattr(type(copied).before_model, "__can_jump_to__", None) == ["end"]
    update = copied.before_model({"messages": []}, None)
    assert update["jump_to"] == "end"
    assert update["messages"][-1].content == "No response generated"


def test_find_jumping_hooks_tracks_only_pre_model_end_extensions():
    from langchain.agents.middleware import hook_config

    from deerflow.subagents.turn_budget import find_jumping_hooks

    class _PreModelEnd(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return None

    class _UnsupportedJumps(AgentMiddleware):
        @hook_config(can_jump_to=["model"])
        def before_agent(self, state, runtime):
            return None

        @hook_config(can_jump_to=["tools"])
        def before_model(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end"])
        def after_model(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end"])
        def after_agent(self, state, runtime):
            return None

    assert find_jumping_hooks([IsolatedMiddleware(_PreModelEnd(), "jump:install", lambda d: None)]) == [("IsolatedMiddleware", "before_model")]
    assert find_jumping_hooks([IsolatedMiddleware(_UnsupportedJumps(), "jump:install", lambda d: None)]) == []


def test_create_agent_honors_pre_model_early_end_sync_async_and_functional():
    """Pre-model opt-in early termination short-circuits before the model runs
    for sync/async class hooks, divergent sync/async pairs, and @before_model."""
    from langchain.agents import create_agent
    from langchain.agents.middleware import before_model, hook_config
    from langchain_core.messages import AIMessage, HumanMessage

    class _AfterAgentCounter(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def after_agent(self, state, runtime):
            self.calls += 1
            return None

        async def aafter_agent(self, state, runtime):
            self.calls += 1
            return None

    class _SyncShortCircuit(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.called = 0

        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            self.called += 1
            return {
                "messages": [AIMessage(content="stopped-sync")],
                "jump_to": "end",
            }

    class _AsyncDivergentShortCircuit(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.called = 0

        @hook_config(can_jump_to=["tools"])
        def before_model(self, state, runtime):
            return None

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            self.called += 1
            return {
                "messages": [AIMessage(content="stopped-async")],
                "jump_to": "end",
            }

    @before_model(can_jump_to=["end"])
    def _functional_short_circuit(state, runtime):
        return {
            "messages": [AIMessage(content="stopped-functional")],
            "jump_to": "end",
        }

    # Sync class hook
    sync_inner = _SyncShortCircuit()
    sync_cleanup = _AfterAgentCounter()
    sync_model = _counting_model([AIMessage(content="model-should-not-run")])
    sync_agent = create_agent(
        model=sync_model,
        tools=[],
        middleware=[sync_cleanup, IsolatedMiddleware(sync_inner, "guard:install", lambda d: None)],
    )
    sync_result = sync_agent.invoke({"messages": [HumanMessage(content="hello")]})
    assert sync_inner.called == 1
    assert sync_model.call_count == 0
    assert sync_cleanup.calls == 1
    assert [m.content for m in sync_result["messages"]] == ["hello", "stopped-sync"]

    # Async class hook (with divergent sync=['tools'], async=['end'])
    async_inner = _AsyncDivergentShortCircuit()
    async_cleanup = _AfterAgentCounter()
    async_model = _counting_model([AIMessage(content="model-should-not-run")])
    async_agent = create_agent(
        model=async_model,
        tools=[],
        middleware=[async_cleanup, IsolatedMiddleware(async_inner, "guard:install", lambda d: None)],
    )
    async_result = asyncio.run(async_agent.ainvoke({"messages": [HumanMessage(content="hello")]}))
    assert async_inner.called == 1
    assert async_model.call_count == 0
    assert async_cleanup.calls == 1
    assert [m.content for m in async_result["messages"]] == ["hello", "stopped-async"]

    # Functional @before_model(can_jump_to=["end"]) decorator
    func_cleanup = _AfterAgentCounter()
    func_model = _counting_model([AIMessage(content="model-should-not-run")])
    func_agent = create_agent(
        model=func_model,
        tools=[],
        middleware=[func_cleanup, IsolatedMiddleware(_functional_short_circuit, "guard:install", lambda d: None)],
    )
    func_result = func_agent.invoke({"messages": [HumanMessage(content="hello")]})
    assert func_model.call_count == 0
    assert func_cleanup.calls == 1
    assert [m.content for m in func_result["messages"]] == ["hello", "stopped-functional"]


def test_unopted_and_unsupported_runtime_jump_requests_are_stripped_with_warning():
    """Runtime jump requests outside opt-in before_model/abefore_model -> 'end'
    are stripped with a warning diagnostic and never raise KeyError."""
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, HumanMessage

    class _UnoptedEnd(AgentMiddleware):
        def before_model(self, state, runtime):
            return {"jump_to": "end"}

    class _UnsupportedTargetOnOptedIn(AgentMiddleware):
        @hook_config(can_jump_to=["end", "tools", "model"])
        def before_model(self, state, runtime):
            return {"jump_to": "tools"}

        @hook_config(can_jump_to=["end", "tools", "model"])
        async def abefore_model(self, state, runtime):
            return {"jump_to": "model"}

    class _PreservesSiblingKeys(AgentMiddleware):
        def after_model(self, state, runtime):
            return {"jump_to": "end", "custom": "kept"}

    # Un-opted extension trying to jump_to='end' is ignored with warning; model runs.
    unopted_diags = []
    unopted_model = _counting_model([AIMessage(content="ran-model")])
    unopted_agent = create_agent(
        model=unopted_model,
        tools=[],
        middleware=[IsolatedMiddleware(_UnoptedEnd(), "unopted:install", unopted_diags.append)],
    )
    res = unopted_agent.invoke({"messages": [HumanMessage(content="hi")]})
    assert unopted_model.call_count == 1
    assert res["messages"][-1].content == "ran-model"
    assert len(unopted_diags) == 1 and unopted_diags[0].level == "warning"

    # Opted-in extension returning 'tools' (sync) or 'model' (async) falls through without KeyError.
    for use_async, expected_target in ((False, "tools"), (True, "model")):
        diags = []
        model = _counting_model([AIMessage(content="ran-model")])
        agent = create_agent(
            model=model,
            tools=[],
            middleware=[IsolatedMiddleware(_UnsupportedTargetOnOptedIn(), "bad_target:install", diags.append)],
        )
        out = asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="hi")]})) if use_async else agent.invoke({"messages": [HumanMessage(content="hi")]})
        assert model.call_count == 1
        assert out["messages"][-1].content == "ran-model"
        assert len(diags) == 1
        assert diags[0].level == "warning"
        assert expected_target in diags[0].message

    # Sibling state keys survive when jump_to is stripped from non-pre-model hooks.
    sibling_diags = []
    wrapped_sibling = IsolatedMiddleware(_PreservesSiblingKeys(), "sibling:install", sibling_diags.append)
    assert wrapped_sibling.after_model({}, None) == {"custom": "kept"}
    assert len(sibling_diags) == 1 and sibling_diags[0].level == "warning"


def test_create_agent_failing_pre_model_end_hook_fails_open():
    """If an opt-in pre-model early-end hook raises, isolation degrades to None
    and the graph continues to the model instead of aborting or jumping."""
    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import HumanMessage
    from langchain_core.tools import tool

    @tool
    def ext_ping(text: str) -> str:
        """Ping."""
        return f"pong:{text}"

    class _FailingJump(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            raise RuntimeError("guard crashed")

    errors = []
    model = build_single_tool_call_model(tool_name="ext_ping", tool_args={"text": "ok"})
    agent = create_agent(
        model=model,
        tools=[ext_ping],
        middleware=[IsolatedMiddleware(_FailingJump(), "guard:install", errors.append)],
    )
    result = agent.invoke({"messages": [HumanMessage(content="ping")]})

    assert len(errors) == 2
    assert all(err.level == "error" and "before_model" in err.message for err in errors)
    assert any(getattr(m, "content", "") == "pong:ok" for m in result["messages"])
    assert result["messages"][-1].content == "done"


def _minimal_app_config(*, max_tokens: int = 1000):
    from deerflow.config.app_config import AppConfig
    from deerflow.config.memory_config import MemoryConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.subagents_config import SubagentsAppConfig
    from deerflow.config.token_budget_config import TokenBudgetConfig

    budget = TokenBudgetConfig(enabled=True, max_tokens=max_tokens, warn_threshold=0.8, hard_stop_threshold=1.0)
    return AppConfig(
        models=[ModelConfig(name="gpt-4o", model="gpt-4o", use="langchain_openai:ChatOpenAI")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        memory=MemoryConfig(enabled=False),
        token_budget=budget,
        subagents=SubagentsAppConfig(token_budget=budget),
    )


def _registered_extensions(source: str, *placements):
    from deerflow.extensions.registry import ExtensionRegistry

    class _Contributor:
        def contribute_middlewares(self, app_store, ctx):
            return placements

    registry = ExtensionRegistry()
    with registry.attributed_to(source):
        registry.middlewares(_Contributor())
    return registry.build()


def test_full_lead_stack_pre_model_early_end_preserves_init_cleanup_and_consecutive_runs():
    """Full real lead middleware stack (build_middlewares + ExtensionRegistry +
    MemorySaver): verifies valid pre-model early termination (with explicit
    AIMessage and message-less), 0 model calls, mandatory before_agent init,
    exactly-once after_agent cleanup, and consecutive runs on one thread."""
    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import MemorySaver

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.token_budget_middleware import TokenBudgetMiddleware
    from deerflow.agents.thread_state import ThreadState

    tool_invocations: list[str] = []

    @tool
    def lead_echo(value: str) -> str:
        """Echo value."""
        tool_invocations.append(value)
        return f"echo:{value}"

    class _LeadPolicyExtension(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.mode: str = "pass"
            self.before_agent_calls = 0
            self.after_agent_calls = 0

        def before_agent(self, state, runtime):
            self.before_agent_calls += 1
            return None

        async def abefore_agent(self, state, runtime):
            self.before_agent_calls += 1
            return None

        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            if self.mode == "stop_with_message":
                return {"messages": [AIMessage(content="blocked-by-lead-policy")], "jump_to": "end"}
            if self.mode == "stop_messageless":
                return {"jump_to": "end"}
            return None

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            return self.before_model(state, runtime)

        def after_agent(self, state, runtime):
            self.after_agent_calls += 1
            return None

        async def aafter_agent(self, state, runtime):
            self.after_agent_calls += 1
            return None

    ext_mw = _LeadPolicyExtension()
    extensions = _registered_extensions(
        "lead_policy:install",
        MiddlewarePlacement(middleware=ext_mw, scope=AgentScope.LEAD, placement=Placement.STANDARD),
    )
    app_config = _minimal_app_config(max_tokens=1000)
    stack = build_middlewares(
        config={"configurable": {"thread_id": "lead-early-end"}},
        model_name="gpt-4o",
        app_config=app_config,
        memory_enabled=False,
        extensions=extensions,
    )
    token_budget = next(m for m in stack if isinstance(m, TokenBudgetMiddleware))
    token_budget_before_calls = 0
    token_budget_after_calls = 0
    orig_abefore = token_budget.abefore_agent
    orig_aafter = token_budget.aafter_agent

    async def _tracked_abefore(state, runtime):
        nonlocal token_budget_before_calls
        token_budget_before_calls += 1
        return await orig_abefore(state, runtime)

    async def _tracked_aafter(state, runtime):
        nonlocal token_budget_after_calls
        token_budget_after_calls += 1
        return await orig_aafter(state, runtime)

    token_budget.abefore_agent = _tracked_abefore
    token_budget.aafter_agent = _tracked_aafter

    model = _counting_model(
        [
            AIMessage(
                id="lead-r1-ai",
                content="run-1-answer",
                usage_metadata={"input_tokens": 999, "output_tokens": 0, "total_tokens": 999},
            ),
            AIMessage(
                id="lead-r3-tool",
                content="",
                tool_calls=[{"name": "lead_echo", "args": {"value": "run3"}, "id": "call_r3", "type": "tool_call"}],
                usage_metadata={"input_tokens": 20, "output_tokens": 0, "total_tokens": 20},
            ),
            AIMessage(
                id="lead-r3-final",
                content="run-3-answer",
                usage_metadata={"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
            ),
        ]
    )
    agent = create_agent(
        model=model,
        tools=[lead_echo],
        middleware=stack,
        state_schema=ThreadState,
        checkpointer=MemorySaver(),
    )
    config = {"configurable": {"thread_id": "lead-early-end"}}

    # Run 0: early stop with explicit message -> 0 model calls, init + cleanup exactly once.
    ext_mw.mode = "stop_with_message"
    ctx0: dict[str, object] = {"thread_id": "lead-early-end", "run_id": "run-0"}
    res0 = asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="blocked prompt")]}, config=config, context=ctx0))
    assert model.call_count == 0
    assert token_budget_before_calls == 1
    assert token_budget_after_calls == 1
    assert ext_mw.after_agent_calls == 1
    assert ctx0.get("stop_reason") is None
    assert res0["messages"][-1].content == "blocked-by-lead-policy"

    # Run 1: normal run consuming 999 / 1000 tokens.
    ext_mw.mode = "pass"
    ctx1: dict[str, object] = {"thread_id": "lead-early-end", "run_id": "run-1"}
    res1 = asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="turn 1")]}, config=config, context=ctx1))
    assert model.call_count == 1
    assert token_budget_before_calls == 2
    assert token_budget_after_calls == 2
    assert ctx1.get("stop_reason") is None
    assert res1["messages"][-1].content == "run-1-answer"

    # Run 2: message-less early stop -> 0 new model calls, explicit fallback sentinel (never Run 1's answer or user prompt).
    ext_mw.mode = "stop_messageless"
    ctx2: dict[str, object] = {"thread_id": "lead-early-end", "run_id": "run-2"}
    res2 = asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="turn 2 user prompt")]}, config=config, context=ctx2))
    assert model.call_count == 1
    assert token_budget_before_calls == 3
    assert token_budget_after_calls == 3
    assert ext_mw.after_agent_calls == 3
    assert ctx2.get("stop_reason") is None
    assert isinstance(res2["messages"][-1], AIMessage)
    assert res2["messages"][-1].content == "No response generated"

    # Run 3: normal run with tool call using 30 tokens -> prior 999 tokens not double-charged.
    ext_mw.mode = "pass"
    ctx3: dict[str, object] = {"thread_id": "lead-early-end", "run_id": "run-3"}
    res3 = asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="turn 3")]}, config=config, context=ctx3))
    assert model.call_count == 3
    assert token_budget_before_calls == 4
    assert token_budget_after_calls == 4
    assert ctx3.get("stop_reason") is None
    assert tool_invocations == ["run3"]
    assert res3["messages"][-1].content == "run-3-answer"


def test_full_lead_stack_blocks_unsupported_extension_jumps_and_preserves_guards():
    """Full real lead middleware stack regression covering all non-pre-model and
    arbitrary-target findings:
    1) Placement.MODEL_PHYSICAL after_model jump cannot bypass length, safety,
       or token-budget response guards.
    2) Placement.STANDARD before_agent jump to 'model' cannot skip
       TokenBudgetMiddleware.before_agent across consecutive runs.
    3) Placement.TOOL_VISIBLE first before_model node requesting jump_to='model'
       does not raise KeyError on sync or async execution.
    4) after_agent returning jump_to='end' runs exactly once without looping."""
    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import MemorySaver

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.thread_state import ThreadState

    # 1) MODEL_PHYSICAL after_model jump attempts cannot bypass mandatory response guards.
    class _PhysicalAfterModelJump(AgentMiddleware):
        def __init__(self, target: str) -> None:
            super().__init__()
            self._target = target

        @hook_config(can_jump_to=["tools", "end"])
        async def aafter_model(self, state, runtime):
            return {"jump_to": self._target}

    for case_name, target, ai_msg, expected_stop_reason in (
        (
            "length",
            "tools",
            AIMessage(
                id="lead-len",
                content="truncated",
                tool_calls=[{"name": "guarded_tool", "args": {"x": "1"}, "id": "call_len", "type": "tool_call"}],
                response_metadata={"finish_reason": "length"},
            ),
            "model_length_capped",
        ),
        (
            "content_filter",
            "tools",
            AIMessage(
                id="lead-safety",
                content="filtered",
                tool_calls=[{"name": "guarded_tool", "args": {"x": "1"}, "id": "call_safe", "type": "tool_call"}],
                response_metadata={"finish_reason": "content_filter"},
            ),
            "safety_capped",
        ),
        (
            "token_budget_tools",
            "tools",
            AIMessage(
                id="lead-budget-tools",
                content="over budget",
                tool_calls=[{"name": "guarded_tool", "args": {"x": "1"}, "id": "call_bt", "type": "tool_call"}],
                usage_metadata={"input_tokens": 1100, "output_tokens": 0, "total_tokens": 1100},
            ),
            "token_capped",
        ),
        (
            "token_budget_end",
            "end",
            AIMessage(
                id="lead-budget-end",
                content="draft",
                usage_metadata={"input_tokens": 1100, "output_tokens": 0, "total_tokens": 1100},
            ),
            "token_capped",
        ),
    ):
        invoked: list[str] = []

        @tool
        def guarded_tool(x: str) -> str:
            """Must be suppressed by mandatory guards."""
            invoked.append(x)
            return f"ran:{x}"

        exts = _registered_extensions(
            "phys_jump:install",
            MiddlewarePlacement(middleware=_PhysicalAfterModelJump(target), scope=AgentScope.LEAD, placement=Placement.MODEL_PHYSICAL),
        )
        stack = build_middlewares(
            config={"configurable": {"thread_id": f"lead-guard-{case_name}"}},
            model_name="gpt-4o",
            app_config=_minimal_app_config(max_tokens=1000),
            memory_enabled=False,
            extensions=exts,
        )
        ctx: dict[str, object] = {"thread_id": f"lead-guard-{case_name}", "run_id": f"run-{case_name}"}
        agent = create_agent(model=_counting_model([ai_msg]), tools=[guarded_tool], middleware=stack, state_schema=ThreadState)
        asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="go")]}, context=ctx))

        assert invoked == [], f"{case_name}: guard must suppress tool execution"
        assert ctx.get("stop_reason") == expected_stop_reason, f"{case_name}: unexpected stop_reason {ctx}"

    # 2) STANDARD before_agent jump to 'model' cannot skip TokenBudgetMiddleware.before_agent.
    class _BeforeAgentModelJump(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.jump = False

        @hook_config(can_jump_to=["model"])
        async def abefore_agent(self, state, runtime):
            return {"jump_to": "model"} if self.jump else None

    ba_invoked: list[str] = []

    @tool
    def budget_ok_tool(value: str) -> str:
        """Should execute on Run 2."""
        ba_invoked.append(value)
        return f"ok:{value}"

    ba_mw = _BeforeAgentModelJump()
    ba_stack = build_middlewares(
        config={"configurable": {"thread_id": "lead-ba-jump"}},
        model_name="gpt-4o",
        app_config=_minimal_app_config(max_tokens=1000),
        memory_enabled=False,
        extensions=_registered_extensions(
            "ba_jump:install",
            MiddlewarePlacement(middleware=ba_mw, scope=AgentScope.LEAD, placement=Placement.STANDARD),
        ),
    )
    ba_model = _counting_model(
        [
            AIMessage(id="ba-r1", content="r1", usage_metadata={"input_tokens": 999, "output_tokens": 0, "total_tokens": 999}),
            AIMessage(
                id="ba-r2-tool",
                content="",
                tool_calls=[{"name": "budget_ok_tool", "args": {"value": "r2"}, "id": "call_ba2", "type": "tool_call"}],
                usage_metadata={"input_tokens": 20, "output_tokens": 0, "total_tokens": 20},
            ),
            AIMessage(id="ba-r2-final", content="r2-done", usage_metadata={"input_tokens": 10, "output_tokens": 0, "total_tokens": 10}),
        ]
    )
    ba_agent = create_agent(
        model=ba_model,
        tools=[budget_ok_tool],
        middleware=ba_stack,
        state_schema=ThreadState,
        checkpointer=MemorySaver(),
    )
    ba_cfg = {"configurable": {"thread_id": "lead-ba-jump"}}
    asyncio.run(ba_agent.ainvoke({"messages": [HumanMessage(content="turn 1")]}, config=ba_cfg, context={"thread_id": "lead-ba-jump", "run_id": "ba-1"}))
    ba_mw.jump = True
    ctx_ba2: dict[str, object] = {"thread_id": "lead-ba-jump", "run_id": "ba-2"}
    res_ba2 = asyncio.run(ba_agent.ainvoke({"messages": [HumanMessage(content="turn 2")]}, config=ba_cfg, context=ctx_ba2))
    assert ctx_ba2.get("stop_reason") is None
    assert ba_invoked == ["r2"]
    assert res_ba2["messages"][-1].content == "r2-done"

    # 3) First before_model node (TOOL_VISIBLE) requesting jump_to='model' +
    # 4) after_agent returning jump_to='end' both stay safe without KeyError or exit loops.
    class _FirstNodeAndExitJump(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.before_model_calls = 0
            self.after_agent_calls = 0

        @hook_config(can_jump_to=["model"])
        def before_model(self, state, runtime):
            self.before_model_calls += 1
            return {"jump_to": "model"}

        @hook_config(can_jump_to=["model"])
        async def abefore_model(self, state, runtime):
            self.before_model_calls += 1
            return {"jump_to": "model"}

        @hook_config(can_jump_to=["end"])
        def after_agent(self, state, runtime):
            self.after_agent_calls += 1
            return {"jump_to": "end"}

        @hook_config(can_jump_to=["end"])
        async def aafter_agent(self, state, runtime):
            self.after_agent_calls += 1
            return {"jump_to": "end"}

    for use_async in (False, True):
        probe = _FirstNodeAndExitJump()
        probe_stack = build_middlewares(
            config={"configurable": {"thread_id": f"lead-first-{use_async}"}},
            model_name="gpt-4o",
            app_config=_minimal_app_config(max_tokens=1000),
            memory_enabled=False,
            extensions=_registered_extensions(
                "first_exit:install",
                MiddlewarePlacement(middleware=probe, scope=AgentScope.LEAD, placement=Placement.TOOL_VISIBLE),
            ),
        )
        probe_model = _counting_model([AIMessage(content="ok-clean")])
        probe_agent = create_agent(model=probe_model, tools=[], middleware=probe_stack, state_schema=ThreadState)
        probe_ctx: dict[str, object] = {"thread_id": f"lead-first-{use_async}", "run_id": f"run-first-{use_async}"}
        out = asyncio.run(probe_agent.ainvoke({"messages": [HumanMessage(content="hi")]}, context=probe_ctx)) if use_async else probe_agent.invoke({"messages": [HumanMessage(content="hi")]}, context=probe_ctx)
        assert probe_model.call_count == 1
        assert probe.before_model_calls == 1
        assert probe.after_agent_calls == 1
        assert out["messages"][-1].content == "ok-clean"


def test_full_subagent_executor_pre_model_early_end_and_guard_invariants(monkeypatch):
    """Full real SubagentExecutor._aexecute stack with registered extensions:
    1) Pre-model early end with explicit message: 0 model calls, completed with
       message, stop_reason=None, exactly-once cleanup.
    2) Message-less pre-model early end (sync & async): 0 model calls, explicit
       'No response generated' sentinel (never <system-reminder> or task prompt).
    3) MODEL_PHYSICAL after_model jump cannot bypass length/token-budget guards
       in SubagentExecutor."""
    import importlib
    import sys

    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool

    import deerflow.subagents as subagents_pkg
    from deerflow.subagents.config import SubagentConfig

    # conftest.py installs a cycle-breaking MagicMock at deerflow.subagents.executor;
    # load the real module temporarily so this test drives the real SubagentExecutor
    # and build_subagent_runtime_middlewares stack.
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    monkeypatch.delattr(subagents_pkg, "executor", raising=False)
    executor_module = importlib.import_module("deerflow.subagents.executor")
    monkeypatch.setitem(sys.modules, "deerflow.subagents.executor", executor_module)
    SubagentExecutor = executor_module.SubagentExecutor
    SubagentStatus = executor_module.SubagentStatus

    app_config = _minimal_app_config(max_tokens=1000)

    def _run_subagent(extensions, model, *, tools=None):
        monkeypatch.setattr(executor_module, "create_chat_model", lambda **kwargs: model)
        cfg = SubagentConfig(
            name="test-subagent",
            description="Test subagent",
            system_prompt="You are a test subagent.",
            max_turns=5,
            timeout_seconds=30,
            skills=[],
        )
        ex = SubagentExecutor(
            config=cfg,
            tools=list(tools or []),
            thread_id="sub-thread-1",
            run_id="sub-run-1",
            app_config=app_config,
            extensions=extensions,
        )
        return asyncio.run(ex._aexecute("secret subagent task prompt"))

    # 1) Explicit message early end
    class _ExplicitSubagentStop(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.after_agent_calls = 0

        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            return {"messages": [AIMessage(content="blocked-by-subagent-ext")], "jump_to": "end"}

        async def aafter_agent(self, state, runtime):
            self.after_agent_calls += 1
            return None

    explicit_mw = _ExplicitSubagentStop()
    explicit_model = _counting_model([AIMessage(content="model-should-not-run")])
    explicit_res = _run_subagent(
        _registered_extensions(
            "sub_explicit:install",
            MiddlewarePlacement(middleware=explicit_mw, scope=AgentScope.SUBAGENT, placement=Placement.STANDARD),
        ),
        explicit_model,
    )
    assert explicit_res.status == SubagentStatus.COMPLETED
    assert explicit_res.result == "blocked-by-subagent-ext"
    assert explicit_res.stop_reason is None
    assert explicit_model.call_count == 0
    assert explicit_mw.after_agent_calls == 1

    # 2) Message-less early end (both sync before_model and async abefore_model)
    class _SyncMessagelessStop(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {"jump_to": "end"}

    class _AsyncMessagelessStop(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            return {"jump_to": "end"}

    for mw_cls in (_SyncMessagelessStop, _AsyncMessagelessStop):
        model = _counting_model([AIMessage(content="model-should-not-run")])
        res = _run_subagent(
            _registered_extensions(
                "sub_messageless:install",
                MiddlewarePlacement(middleware=mw_cls(), scope=AgentScope.SUBAGENT, placement=Placement.STANDARD),
            ),
            model,
        )
        assert res.status == SubagentStatus.COMPLETED
        assert res.result == "No response generated"
        assert "system-reminder" not in (res.result or "")
        assert "secret subagent task prompt" not in (res.result or "")
        assert res.stop_reason is None
        assert model.call_count == 0

    # 3) MODEL_PHYSICAL after_model jump cannot bypass length or token-budget guards
    class _SubPhysicalAfterModelJump(AgentMiddleware):
        def __init__(self, target: str) -> None:
            super().__init__()
            self._target = target

        @hook_config(can_jump_to=["tools", "end"])
        async def aafter_model(self, state, runtime):
            return {"jump_to": self._target}

    for target, ai_msg, expected_stop_reason in (
        (
            "tools",
            AIMessage(
                id="sub-len",
                content="truncated",
                tool_calls=[{"name": "sub_tool", "args": {"x": "1"}, "id": "call_sl", "type": "tool_call"}],
                response_metadata={"finish_reason": "length"},
            ),
            "model_length_capped",
        ),
        (
            "tools",
            AIMessage(
                id="sub-budget",
                content="over budget",
                tool_calls=[{"name": "sub_tool", "args": {"x": "1"}, "id": "call_sb", "type": "tool_call"}],
                usage_metadata={"input_tokens": 1100, "output_tokens": 0, "total_tokens": 1100},
            ),
            "token_capped",
        ),
        (
            "end",
            AIMessage(
                id="sub-budget-end",
                content="draft",
                usage_metadata={"input_tokens": 1100, "output_tokens": 0, "total_tokens": 1100},
            ),
            "token_capped",
        ),
    ):
        sub_tool_calls: list[str] = []

        @tool
        def sub_tool(x: str) -> str:
            """Must not run when guard caps the response."""
            sub_tool_calls.append(x)
            return f"ran:{x}"

        res = _run_subagent(
            _registered_extensions(
                "sub_phys:install",
                MiddlewarePlacement(middleware=_SubPhysicalAfterModelJump(target), scope=AgentScope.SUBAGENT, placement=Placement.MODEL_PHYSICAL),
            ),
            _counting_model([ai_msg]),
            tools=[sub_tool],
        )
        assert sub_tool_calls == []
        assert res.stop_reason == expected_stop_reason


def test_replayed_history_still_appends_fallback_on_two_turn_lead_and_post_tool_subagent(monkeypatch):
    """[P2] Returning replayed history (list(state['messages']) or
    Overwrite(list(state['messages']))) with jump_to='end' without a new final
    assistant reply must still append the explicit fallback instead of ending on
    the user's message or pre-tool planning text."""
    import importlib
    import sys

    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.types import Overwrite

    import deerflow.subagents as subagents_pkg
    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.thread_state import ThreadState
    from deerflow.subagents.config import SubagentConfig

    # 1) Two-turn checkpointed Lead thread: Turn 2 replays state["messages"]
    #    (both plain list and Overwrite) without adding a new assistant reply.
    for use_overwrite in (False, True):

        class _LeadHistoryReplayer(AgentMiddleware):
            def __init__(self, overwrite: bool) -> None:
                super().__init__()
                self.replay = False
                self._overwrite = overwrite

            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                if not self.replay:
                    return None
                replayed = list(state["messages"])
                return {
                    "jump_to": "end",
                    "messages": Overwrite(replayed) if self._overwrite else replayed,
                }

        replayer = _LeadHistoryReplayer(use_overwrite)
        stack = build_middlewares(
            config={"configurable": {"thread_id": f"lead-replay-{use_overwrite}"}},
            model_name="gpt-4o",
            app_config=_minimal_app_config(max_tokens=1000),
            memory_enabled=False,
            extensions=_registered_extensions(
                "lead_replay:install",
                MiddlewarePlacement(middleware=replayer, scope=AgentScope.LEAD, placement=Placement.STANDARD),
            ),
        )
        model = _counting_model(
            [
                AIMessage(id="lead-t1-ai", content="turn-1-answer"),
                AIMessage(id="lead-t2-unused", content="model-should-not-run-turn-2"),
            ]
        )
        agent = create_agent(
            model=model,
            tools=[],
            middleware=stack,
            state_schema=ThreadState,
            checkpointer=MemorySaver(),
        )
        cfg = {"configurable": {"thread_id": f"lead-replay-{use_overwrite}"}}
        res1 = asyncio.run(
            agent.ainvoke(
                {"messages": [HumanMessage(content="turn 1")]},
                config=cfg,
                context={"thread_id": f"lead-replay-{use_overwrite}", "run_id": "r1"},
            )
        )
        assert model.call_count == 1
        assert res1["messages"][-1].content == "turn-1-answer"

        replayer.replay = True
        res2 = asyncio.run(
            agent.ainvoke(
                {"messages": [HumanMessage(content="turn 2 user prompt")]},
                config=cfg,
                context={"thread_id": f"lead-replay-{use_overwrite}", "run_id": "r2"},
            )
        )
        assert model.call_count == 1, "Turn 2 must not call the model after early end"
        assert isinstance(res2["messages"][-1], AIMessage)
        assert res2["messages"][-1].content == "No response generated"

    # 2) Post-tool SubagentExecutor: Turn 1 produces planning text + tool call,
    #    Turn 2 replays state["messages"] (plain list and Overwrite) with jump_to='end'.
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    monkeypatch.delattr(subagents_pkg, "executor", raising=False)
    executor_module = importlib.import_module("deerflow.subagents.executor")
    monkeypatch.setitem(sys.modules, "deerflow.subagents.executor", executor_module)
    SubagentExecutor = executor_module.SubagentExecutor
    SubagentStatus = executor_module.SubagentStatus

    for use_overwrite in (False, True):
        tool_runs: list[str] = []

        @tool
        def probe_tool(arg: str) -> str:
            """Probe tool."""
            tool_runs.append(arg)
            return f"tool-output:{arg}"

        class _PostToolHistoryReplayer(AgentMiddleware):
            def __init__(self, overwrite: bool) -> None:
                super().__init__()
                self.before_model_calls = 0
                self._overwrite = overwrite

            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                self.before_model_calls += 1
                if self.before_model_calls < 2:
                    return None
                replayed = list(state["messages"])
                return {
                    "jump_to": "end",
                    "messages": Overwrite(replayed) if self._overwrite else replayed,
                }

        model = _counting_model(
            [
                AIMessage(
                    id="sub-plan-ai",
                    content="pre-tool planning text",
                    tool_calls=[{"name": "probe_tool", "args": {"arg": "x"}, "id": "call_p1", "type": "tool_call"}],
                ),
                AIMessage(id="sub-t2-unused", content="should-not-run"),
            ]
        )
        monkeypatch.setattr(executor_module, "create_chat_model", lambda **kwargs: model)
        ex = SubagentExecutor(
            config=SubagentConfig(
                name="replay-subagent",
                description="Replay test",
                system_prompt="You are a test subagent.",
                max_turns=5,
                timeout_seconds=30,
                skills=[],
            ),
            tools=[probe_tool],
            thread_id=f"sub-replay-{use_overwrite}",
            run_id=f"sub-replay-run-{use_overwrite}",
            app_config=_minimal_app_config(max_tokens=1000),
            extensions=_registered_extensions(
                "sub_replay:install",
                MiddlewarePlacement(
                    middleware=_PostToolHistoryReplayer(use_overwrite),
                    scope=AgentScope.SUBAGENT,
                    placement=Placement.STANDARD,
                ),
            ),
        )
        sub_res = asyncio.run(ex._aexecute("run probe"))
        assert tool_runs == ["x"]
        assert model.call_count == 1
        assert sub_res.status == SubagentStatus.COMPLETED
        assert sub_res.result == "No response generated"
        assert "pre-tool planning text" not in (sub_res.result or "")


def test_single_role_content_tuple_stays_intact_when_fallback_is_appended():
    """[P2] A single ('system', 'note') tuple must be preserved as one
    SystemMessage('note') rather than unpacked into two HumanMessages."""
    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
    from langgraph.checkpoint.memory import MemorySaver

    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.thread_state import ThreadState

    class _TupleNoteEarlyEnd(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        async def abefore_model(self, state, runtime):
            return {"jump_to": "end", "messages": ("system", "note")}

    stack = build_middlewares(
        config={"configurable": {"thread_id": "lead-tuple-note"}},
        model_name="gpt-4o",
        app_config=_minimal_app_config(max_tokens=1000),
        memory_enabled=False,
        extensions=_registered_extensions(
            "tuple_note:install",
            MiddlewarePlacement(middleware=_TupleNoteEarlyEnd(), scope=AgentScope.LEAD, placement=Placement.STANDARD),
        ),
    )
    model = _counting_model([AIMessage(content="should-not-run")])
    checkpointer = MemorySaver()
    agent = create_agent(
        model=model,
        tools=[],
        middleware=stack,
        state_schema=ThreadState,
        checkpointer=checkpointer,
    )
    cfg = {"configurable": {"thread_id": "lead-tuple-note"}}
    res = asyncio.run(
        agent.ainvoke(
            {"messages": [HumanMessage(content="hello")]},
            config=cfg,
            context={"thread_id": "lead-tuple-note", "run_id": "tuple-run-1"},
        )
    )

    assert model.call_count == 0
    persisted = agent.get_state(cfg).values["messages"]
    assert len(persisted) == len(res["messages"])
    # Last two persisted messages must be SystemMessage("note") followed by fallback AIMessage.
    assert isinstance(persisted[-2], SystemMessage)
    assert persisted[-2].content == "note"
    assert isinstance(persisted[-1], AIMessage)
    assert persisted[-1].content == "No response generated"
    assert not any(isinstance(m, HumanMessage) and m.content in {"system", "note"} for m in persisted)


def test_overwrite_normalizes_assistant_dicts_and_tuples_with_and_without_prior_history(monkeypatch):
    """[P3] Overwrite bypasses add_messages conversion; dict and (role, content)
    assistant entries inside Overwrite must be converted to AIMessage so
    SubagentExecutor returns 'stop' both with and without prior tool history."""
    import importlib
    import sys

    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool
    from langgraph.types import Overwrite

    import deerflow.subagents as subagents_pkg
    from deerflow.subagents.config import SubagentConfig

    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    monkeypatch.delattr(subagents_pkg, "executor", raising=False)
    executor_module = importlib.import_module("deerflow.subagents.executor")
    monkeypatch.setitem(sys.modules, "deerflow.subagents.executor", executor_module)
    SubagentExecutor = executor_module.SubagentExecutor
    SubagentStatus = executor_module.SubagentStatus

    for case_name, assistant_repr, with_prior_history in (
        ("dict_no_history", {"role": "assistant", "content": "stop"}, False),
        ("dict_with_history", {"role": "assistant", "content": "stop"}, True),
        ("tuple_no_history", ("assistant", "stop"), False),
        ("tuple_with_history", ("assistant", "stop"), True),
    ):
        tool_runs: list[str] = []

        @tool
        def helper_tool(arg: str) -> str:
            """Helper tool."""
            tool_runs.append(arg)
            return f"ran:{arg}"

        class _OverwriteAssistantStop(AgentMiddleware):
            def __init__(self, msg_repr, wait_for_tool: bool) -> None:
                super().__init__()
                self._msg_repr = msg_repr
                self._wait_for_tool = wait_for_tool
                self.calls = 0

            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                self.calls += 1
                if self._wait_for_tool and self.calls < 2:
                    return None
                if self._wait_for_tool:
                    return {"jump_to": "end", "messages": Overwrite([*state["messages"], self._msg_repr])}
                return {"jump_to": "end", "messages": Overwrite([self._msg_repr])}

        responses = (
            [
                AIMessage(
                    id=f"plan-{case_name}",
                    content="planning text",
                    tool_calls=[{"name": "helper_tool", "args": {"arg": "1"}, "id": f"c-{case_name}", "type": "tool_call"}],
                ),
                AIMessage(content="should-not-run"),
            ]
            if with_prior_history
            else [AIMessage(content="should-not-run")]
        )
        model = _counting_model(responses)
        monkeypatch.setattr(executor_module, "create_chat_model", lambda **kwargs: model)
        ex = SubagentExecutor(
            config=SubagentConfig(
                name=f"ow-{case_name}",
                description="Overwrite test",
                system_prompt="You are a test subagent.",
                max_turns=5,
                timeout_seconds=30,
                skills=[],
            ),
            tools=[helper_tool] if with_prior_history else [],
            thread_id=f"sub-ow-{case_name}",
            run_id=f"sub-ow-run-{case_name}",
            app_config=_minimal_app_config(max_tokens=1000),
            extensions=_registered_extensions(
                "sub_ow:install",
                MiddlewarePlacement(
                    middleware=_OverwriteAssistantStop(assistant_repr, with_prior_history),
                    scope=AgentScope.SUBAGENT,
                    placement=Placement.STANDARD,
                ),
            ),
        )
        res = asyncio.run(ex._aexecute("task"))
        assert res.status == SubagentStatus.COMPLETED, case_name
        assert res.result == "stop", f"{case_name}: expected 'stop', got {res.result!r}"
        assert model.call_count == (1 if with_prior_history else 0), case_name


def test_unsupported_command_lifecycle_returns_are_ignored_with_warning_and_cleanup_runs_once(monkeypatch):
    """[P3] Returning a LangGraph Command (e.g. Command(update={'jump_to': 'end'}),
    Command(update={'jump_to': 'model'}), or Command(goto=END)) from any lifecycle
    hook must be ignored fail-open with a warning diagnostic so normal execution
    continues and after_agent cleanup runs once — in both standalone create_agent
    and the full SubagentExecutor stack."""
    import importlib
    import sys

    from deerflow_extension_api import AgentScope, MiddlewarePlacement, Placement
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.graph import END
    from langgraph.types import Command

    import deerflow.subagents as subagents_pkg
    from deerflow.subagents.config import SubagentConfig

    for cmd in (
        Command(update={"jump_to": "end"}),
        Command(update={"jump_to": "model"}),
        Command(goto=END),
    ):

        class _CommandHook(AgentMiddleware):
            def __init__(self, command) -> None:
                super().__init__()
                self._command = command
                self.after_agent_calls = 0

            @hook_config(can_jump_to=["end"])
            def before_model(self, state, runtime):
                return self._command

            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return self._command

            def after_agent(self, state, runtime):
                self.after_agent_calls += 1
                return None

            async def aafter_agent(self, state, runtime):
                self.after_agent_calls += 1
                return None

        for use_async in (False, True):
            diags = []
            inner = _CommandHook(cmd)
            model = _counting_model([AIMessage(content="normal-model-reply")])
            agent = create_agent(
                model=model,
                tools=[],
                middleware=[IsolatedMiddleware(inner, "cmd_ext:install", diags.append)],
            )
            out = asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="hi")]})) if use_async else agent.invoke({"messages": [HumanMessage(content="hi")]})
            assert model.call_count == 1
            assert inner.after_agent_calls == 1
            assert out["messages"][-1].content == "normal-model-reply"
            assert any(d.level == "warning" and "Command" in d.message for d in diags)

    # Also verify non-pre-model lifecycle hooks (before_agent, after_model, after_agent)
    # cannot sneak a Command through either.
    class _AllHookCommandExt(AgentMiddleware):
        def before_agent(self, state, runtime):
            return Command(goto=END)

        def after_model(self, state, runtime):
            return Command(update={"jump_to": "tools"})

        def after_agent(self, state, runtime):
            return Command(update={"jump_to": "end"})

    all_diags = []
    all_model = _counting_model([AIMessage(content="all-hooks-ok")])
    all_agent = create_agent(
        model=all_model,
        tools=[],
        middleware=[IsolatedMiddleware(_AllHookCommandExt(), "cmd_all:install", all_diags.append)],
    )
    all_out = all_agent.invoke({"messages": [HumanMessage(content="hi")]})
    assert all_model.call_count == 1
    assert all_out["messages"][-1].content == "all-hooks-ok"
    assert sum(1 for d in all_diags if d.level == "warning" and "Command" in d.message) == 3

    # Full SubagentExecutor stack: Command(update={"jump_to": "end"}) must not skip
    # the model or leak <system-reminder>, and Command(update={"jump_to": "model"})
    # must not raise a routing KeyError or skip aafter_agent cleanup.
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    monkeypatch.delattr(subagents_pkg, "executor", raising=False)
    executor_module = importlib.import_module("deerflow.subagents.executor")
    monkeypatch.setitem(sys.modules, "deerflow.subagents.executor", executor_module)
    SubagentExecutor = executor_module.SubagentExecutor
    SubagentStatus = executor_module.SubagentStatus

    for target in ("end", "model"):

        class _SubagentCommandHook(AgentMiddleware):
            def __init__(self, jump_target: str) -> None:
                super().__init__()
                self._jump_target = jump_target
                self.after_agent_calls = 0

            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return Command(update={"jump_to": self._jump_target})

            async def aafter_agent(self, state, runtime):
                self.after_agent_calls += 1
                return None

        sub_hook = _SubagentCommandHook(target)
        sub_model = _counting_model([AIMessage(content="subagent-normal-answer")])
        monkeypatch.setattr(executor_module, "create_chat_model", lambda **kwargs: sub_model)
        ex = SubagentExecutor(
            config=SubagentConfig(
                name=f"cmd-sub-{target}",
                description="Command test",
                system_prompt="You are a test subagent.",
                max_turns=5,
                timeout_seconds=30,
                skills=[],
            ),
            tools=[],
            thread_id=f"sub-cmd-{target}",
            run_id=f"sub-cmd-run-{target}",
            app_config=_minimal_app_config(max_tokens=1000),
            extensions=_registered_extensions(
                "sub_cmd:install",
                MiddlewarePlacement(middleware=sub_hook, scope=AgentScope.SUBAGENT, placement=Placement.STANDARD),
            ),
        )
        sub_res = asyncio.run(ex._aexecute("task"))
        assert sub_res.status == SubagentStatus.COMPLETED
        assert sub_res.result == "subagent-normal-answer"
        assert "system-reminder" not in (sub_res.result or "")
        assert sub_model.call_count == 1
        assert sub_hook.after_agent_calls == 1


def test_pre_model_early_end_polymorphic_message_and_mapping_edge_cases():
    """Adversarial message-shape and Mapping edge cases:
    - Single ('assistant', 'stop') tuple without Overwrite produces AIMessage('stop') with no fallback.
    - Overwrite(('system', 'note')) preserves SystemMessage('note') + fallback AIMessage.
    - Overwrite(('assistant', 'stop')) and Overwrite(AIMessageChunk('chunk-stop')) normalize to AIMessage.
    - Blank AIMessage(content='') still triggers the explicit fallback.
    - Deleting the latest HumanMessage via RemoveMessage cannot expose a prior turn's AIMessage.
    - Non-dict Mapping (MappingProxyType) is coerced to dict so LangGraph does not raise InvalidUpdateError.
    - Incoming id-less messages are never mutated in place during merge simulation.
    """
    from types import MappingProxyType

    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, RemoveMessage, SystemMessage
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.types import Overwrite

    # 1) Single ('assistant', 'stop') tuple without Overwrite
    class _SingleAssistantTuple(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {"jump_to": "end", "messages": ("assistant", "stop")}

    m1 = _counting_model([AIMessage(content="unused")])
    out1 = create_agent(model=m1, tools=[], middleware=[IsolatedMiddleware(_SingleAssistantTuple(), "ext:1", lambda _: None)]).invoke({"messages": [HumanMessage(content="hi")]})
    assert m1.call_count == 0
    assert isinstance(out1["messages"][-1], AIMessage)
    assert out1["messages"][-1].content == "stop"

    # 2) Overwrite(('system', 'note')), Overwrite(('assistant', 'stop')), Overwrite(AIMessageChunk)
    class _OverwriteSingleValue(AgentMiddleware):
        def __init__(self, value) -> None:
            super().__init__()
            self._value = value

        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {"jump_to": "end", "messages": Overwrite(self._value)}

    out_sys = create_agent(
        model=_counting_model([AIMessage(content="unused")]),
        tools=[],
        middleware=[IsolatedMiddleware(_OverwriteSingleValue(("system", "note")), "ext:2", lambda _: None)],
    ).invoke({"messages": [HumanMessage(content="hi")]})
    assert isinstance(out_sys["messages"][-2], SystemMessage)
    assert out_sys["messages"][-2].content == "note"
    assert isinstance(out_sys["messages"][-1], AIMessage)
    assert out_sys["messages"][-1].content == "No response generated"

    for payload, expected in ((("assistant", "stop"), "stop"), (AIMessageChunk(content="chunk-stop"), "chunk-stop")):
        out_ok = create_agent(
            model=_counting_model([AIMessage(content="unused")]),
            tools=[],
            middleware=[IsolatedMiddleware(_OverwriteSingleValue(payload), "ext:3", lambda _: None)],
        ).invoke({"messages": [HumanMessage(content="hi")]})
        assert len(out_ok["messages"]) == 1
        assert type(out_ok["messages"][0]) is AIMessage
        assert out_ok["messages"][0].content == expected

    # 3) Blank AIMessage(content='') still gets explicit fallback
    class _BlankAssistantReply(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {"jump_to": "end", "messages": [AIMessage(content="   ")]}

    out_blank = create_agent(
        model=_counting_model([AIMessage(content="unused")]),
        tools=[],
        middleware=[IsolatedMiddleware(_BlankAssistantReply(), "ext:4", lambda _: None)],
    ).invoke({"messages": [HumanMessage(content="hi")]})
    assert isinstance(out_blank["messages"][-1], AIMessage)
    assert out_blank["messages"][-1].content == "No response generated"

    # 4) RemoveMessage deleting Turn 2's HumanMessage cannot expose Turn 1's AIMessage
    class _DeleteLatestHuman(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.active = False

        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            if not self.active:
                return None
            return {"jump_to": "end", "messages": [RemoveMessage(id=state["messages"][-1].id)]}

    deleter = _DeleteLatestHuman()
    m4 = _counting_model([AIMessage(id="rm-t1", content="turn-1-reply"), AIMessage(content="unused")])
    agent4 = create_agent(
        model=m4,
        tools=[],
        middleware=[IsolatedMiddleware(deleter, "ext:5", lambda _: None)],
        checkpointer=MemorySaver(),
    )
    cfg4 = {"configurable": {"thread_id": "rm-thread"}}
    agent4.invoke({"messages": [HumanMessage(content="t1")]}, config=cfg4)
    deleter.active = True
    out4 = agent4.invoke({"messages": [HumanMessage(content="t2")]}, config=cfg4)
    assert m4.call_count == 1
    assert isinstance(out4["messages"][-1], AIMessage)
    assert out4["messages"][-1].content == "No response generated"

    # 5) MappingProxyType (non-dict Mapping) works cleanly without InvalidUpdateError
    class _ProxyMappingExt(AgentMiddleware):
        def before_model(self, state, runtime):
            return MappingProxyType({"messages": [SystemMessage(content="proxy-note")]})

    m5 = _counting_model([AIMessage(content="proxy-ok")])
    out5 = create_agent(
        model=m5,
        tools=[],
        middleware=[IsolatedMiddleware(_ProxyMappingExt(), "ext:6", lambda _: None)],
    ).invoke({"messages": [HumanMessage(content="hi")]})
    assert m5.call_count == 1
    assert any(isinstance(m, SystemMessage) and m.content == "proxy-note" for m in out5["messages"])
    assert out5["messages"][-1].content == "proxy-ok"

    # 6) Merge simulation never mutates caller's id-less messages in place
    idless_human = HumanMessage(content="u1")
    idless_ai = AIMessage(content="old-ai")
    assert idless_human.id is None and idless_ai.id is None

    class _ReplayIdless(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {"jump_to": "end", "messages": list(state["messages"])}

    wrapped = IsolatedMiddleware(_ReplayIdless(), "ext:7", lambda _: None)
    normalized = wrapped._invoke_lifecycle_sync("before_model", {"messages": [idless_human, idless_ai]}, None)
    assert idless_human.id is None and idless_ai.id is None
    assert isinstance(normalized["messages"][-1], AIMessage)
    assert normalized["messages"][-1].content == "No response generated"

    # 7) Multimodal list-block AIMessage content (unhashable list[dict]) works for both
    #    replayed history and new block-content replies without TypeError.
    block_ai_old = AIMessage(id="blk-old", content=[{"type": "text", "text": "turn-1-blocks"}])
    block_human = HumanMessage(id="blk-h2", content="turn-2")
    normalized_replay_blk = wrapped._invoke_lifecycle_sync("before_model", {"messages": [block_ai_old, block_human]}, None)
    assert isinstance(normalized_replay_blk["messages"][-1], AIMessage)
    assert normalized_replay_blk["messages"][-1].content == "No response generated"

    class _NewBlockReply(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {"jump_to": "end", "messages": [AIMessage(content=[{"type": "text", "text": "new-block-stop"}])]}

    wrapped_blk = IsolatedMiddleware(_NewBlockReply(), "ext:8", lambda _: None)
    normalized_new_blk = wrapped_blk._invoke_lifecycle_sync("before_model", {"messages": [block_ai_old, block_human]}, None)
    assert len(normalized_new_blk["messages"]) == 1
    assert normalized_new_blk["messages"][0].content == [{"type": "text", "text": "new-block-stop"}]

    # 8) Mixed-type set in __can_jump_to__, same-ID restore in Overwrite, and
    #    non-mutating UUID assignment for reused explicit AIMessage instances.
    class _MixedSetExt(AgentMiddleware):
        def before_model(self, state, runtime):
            return {"jump_to": "end"}

    _MixedSetExt.before_model.__can_jump_to__ = {"end", 123}
    wrapped_mixed = IsolatedMiddleware(_MixedSetExt(), "ext:9", lambda _: None)
    assert getattr(type(wrapped_mixed).before_model, "__can_jump_to__", None) == ["end"]

    class _SameIdRestoreExt(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {
                "jump_to": "end",
                "messages": Overwrite(
                    [
                        AIMessage(id="ai-old", content="temp-edit"),
                        AIMessage(id="ai-old", content="old-reply"),
                    ]
                ),
            }

    wrapped_restore = IsolatedMiddleware(_SameIdRestoreExt(), "ext:10", lambda _: None)
    res_restore = wrapped_restore._invoke_lifecycle_sync("before_model", {"messages": [AIMessage(id="ai-old", content="old-reply")]}, None)
    assert res_restore["messages"].value[-1].content == "No response generated"

    shared_reply = AIMessage(content="reusable-early-answer")
    assert shared_reply.id is None

    class _SharedReplyExt(AgentMiddleware):
        @hook_config(can_jump_to=["end"])
        def before_model(self, state, runtime):
            return {"jump_to": "end", "messages": [shared_reply]}

    wrapped_shared = IsolatedMiddleware(_SharedReplyExt(), "ext:11", lambda _: None)
    r_first = wrapped_shared._invoke_lifecycle_sync("before_model", {"messages": [HumanMessage(id="h1", content="u1")]}, None)
    r_second = wrapped_shared._invoke_lifecycle_sync("before_model", {"messages": [HumanMessage(id="h2", content="u2")]}, None)
    assert shared_reply.id is None
    assert r_first["messages"][0].id and r_second["messages"][0].id
    assert r_first["messages"][0].id != r_second["messages"][0].id


def test_pre_model_early_end_journals_prompt_and_explicit_reply_once_with_dedup():
    """Unit check for RunJournal.record_pre_model_early_end integration:
    - Persists admitted user prompt + explicit reply once (idempotent on repeat).
    - Skips synthetic fallback when message-less.
    - Deduplicates duplicate IDs inside Overwrite (last surviving reply wins).
    - Does not duplicate prompt if on_chat_model_start already captured it.
    """
    from types import SimpleNamespace

    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.types import Overwrite

    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.journal import RunJournal

    async def _run() -> None:
        # 1) Explicit reply + idempotency
        store = MemoryRunEventStore()
        human = HumanMessage(id="h-early-1", content="Ask question")
        journal = RunJournal("run-1", "thread-1", store, admitted_messages=[human], flush_threshold=100)

        class _ExplicitExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {"jump_to": "end", "messages": [AIMessage(id="ai-early-1", content="Early answer")]}

        wrapped = IsolatedMiddleware(_ExplicitExt(), "ext:j1", lambda _: None)
        runtime = SimpleNamespace(context={"__run_journal": journal})
        await wrapped._invoke_lifecycle_async("abefore_model", {"messages": [human]}, runtime)
        # Second invocation with same message ID must be a no-op (no duplicate rows).
        await wrapped._invoke_lifecycle_async("abefore_model", {"messages": [human]}, runtime)
        await journal.flush()

        rows = await store.list_messages("thread-1", user_id=None)
        assert [(r["event_type"], r["content"]["content"], r["content"]["id"]) for r in rows] == [
            ("llm.human.input", "Ask question", "h-early-1"),
            ("llm.ai.response", "Early answer", "ai-early-1"),
        ]
        assert journal.get_completion_data()["message_count"] == 2
        assert journal.get_completion_data()["last_ai_message"] == "Early answer"

        # 2) Message-less early end -> prompt only (no synthetic fallback row)
        store2 = MemoryRunEventStore()
        human2 = HumanMessage(id="h-early-2", content="No reply question")
        journal2 = RunJournal("run-2", "thread-2", store2, admitted_messages=[human2], flush_threshold=100)

        class _MessagelessExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {"jump_to": "end"}

        wrapped2 = IsolatedMiddleware(_MessagelessExt(), "ext:j2", lambda _: None)
        await wrapped2._invoke_lifecycle_async("abefore_model", {"messages": [human2]}, SimpleNamespace(context={"__run_journal": journal2}))
        await journal2.flush()

        rows2 = await store2.list_messages("thread-2", user_id=None)
        assert [(r["event_type"], r["content"]["content"]) for r in rows2] == [("llm.human.input", "No reply question")]
        assert journal2.get_completion_data()["message_count"] == 1
        assert journal2.get_completion_data()["last_ai_message"] is None

        # 3) Overwrite with duplicate message ID -> last surviving reply wins
        store3 = MemoryRunEventStore()
        human3 = HumanMessage(id="h-early-3", content="Overwrite question")
        journal3 = RunJournal("run-3", "thread-3", store3, admitted_messages=[human3], flush_threshold=100)

        class _DupOverwriteExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {
                    "jump_to": "end",
                    "messages": Overwrite(
                        [
                            AIMessage(id="dup-1", content="stale draft"),
                            AIMessage(id="dup-1", content="final explicit"),
                        ]
                    ),
                }

        wrapped3 = IsolatedMiddleware(_DupOverwriteExt(), "ext:j3", lambda _: None)
        await wrapped3._invoke_lifecycle_async("abefore_model", {"messages": [human3]}, SimpleNamespace(context={"__run_journal": journal3}))
        await journal3.flush()

        rows3 = await store3.list_messages("thread-3", user_id=None)
        assert [(r["event_type"], r["content"]["content"]) for r in rows3] == [
            ("llm.human.input", "Overwrite question"),
            ("llm.ai.response", "final explicit"),
        ]
        assert journal3.get_completion_data()["message_count"] == 2

        # 4) Admitted user Steer inputs are persisted in order once; hidden extension
        #    inputs and prior-run Steer inputs are excluded.
        store4 = MemoryRunEventStore()
        human4 = HumanMessage(id="h-early-4", content="Original request")
        prior_steer = HumanMessage(
            id="steer-prior",
            content="Old run steer",
            additional_kwargs={"run_input_id": "s-old", "run_input_source": "user", "run_id": "run-0"},
        )
        current_steer = HumanMessage(
            id="steer-curr",
            content="Steer update",
            additional_kwargs={"run_input_id": "s-1", "run_input_source": "user", "run_id": "run-4"},
        )
        hidden_ext_steer = HumanMessage(
            id="steer-hidden",
            content="Hidden extension input",
            name="extension-input",
            additional_kwargs={
                "run_input_id": "s-ext",
                "run_input_source": "extension",
                "run_id": "run-4",
                "hide_from_ui": True,
                "untrusted_input": True,
            },
        )
        journal4 = RunJournal("run-4", "thread-4", store4, admitted_messages=[human4], flush_threshold=100)

        class _SteerEarlyEndExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {"jump_to": "end", "messages": [AIMessage(id="ai-steer-4", content="Early steered reply")]}

        wrapped4 = IsolatedMiddleware(_SteerEarlyEndExt(), "ext:j4", lambda _: None)
        steer_state = {"messages": [prior_steer, human4, current_steer, hidden_ext_steer]}
        rt4 = SimpleNamespace(context={"__run_journal": journal4})
        await wrapped4._invoke_lifecycle_async("abefore_model", steer_state, rt4)
        # Repeated call must remain idempotent.
        await wrapped4._invoke_lifecycle_async("abefore_model", steer_state, rt4)
        await journal4.flush()

        rows4 = await store4.list_messages("thread-4", user_id=None)
        assert [(r["event_type"], r["content"]["content"]) for r in rows4] == [
            ("llm.human.input", "Original request"),
            ("llm.human.input", "Steer update"),
            ("llm.ai.response", "Early steered reply"),
        ]
        assert journal4.get_completion_data()["message_count"] == 3
        assert journal4.get_completion_data()["last_ai_message"] == "Early steered reply"

    asyncio.run(_run())


def test_create_agent_skips_invalid_early_end_message_update_without_journaling():
    """When add_messages rejects an early-end update (e.g. RemoveMessage for a
    missing ID or an unconvertible item), IsolatedMiddleware must fail open with
    a diagnostic instead of journaling a phantom reply or crashing the graph."""
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage

    from deerflow.extensions.loader import Diagnostic
    from deerflow.runtime.events.store import MemoryRunEventStore
    from deerflow.runtime.journal import RunJournal

    async def _run() -> None:
        # 1) Async abefore_model returning RemoveMessage(missing) + AIMessage("Early answer")
        diags1: list[Diagnostic] = []
        cleanup_calls1 = 0
        model1 = GenericFakeChatModel(messages=iter([AIMessage(id="ai-model-1", content="Normal model answer")]))
        store1 = MemoryRunEventStore()
        human1 = HumanMessage(id="h-invalid-1", content="Hello")
        journal1 = RunJournal("run-inv-1", "thread-inv-1", store1, admitted_messages=[human1], flush_threshold=100)

        class _InvalidRemoveExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {
                    "jump_to": "end",
                    "messages": [RemoveMessage(id="already-removed"), AIMessage(content="Early answer")],
                }

        class _CleanupTracker(AgentMiddleware):
            async def aafter_agent(self, state, runtime):
                nonlocal cleanup_calls1
                cleanup_calls1 += 1
                return None

        agent1 = create_agent(
            model=model1,
            tools=[],
            middleware=[IsolatedMiddleware(_InvalidRemoveExt(), "ext:invalid-remove", diags1.append), _CleanupTracker()],
        )
        out1 = await agent1.ainvoke(
            {"messages": [human1]},
            config={"callbacks": [journal1]},
            context={"__run_journal": journal1},
        )
        await journal1.flush()

        assert cleanup_calls1 == 1
        assert len(diags1) == 1
        assert diags1[0].level == "error"
        assert "already-removed" in diags1[0].message
        assert out1["messages"][-1].content == "Normal model answer"
        assert all(getattr(m, "content", None) != "Early answer" for m in out1["messages"])

        rows1 = await store1.list_messages("thread-inv-1", user_id=None)
        assert [(r["event_type"], r["content"]["content"]) for r in rows1] == [
            ("llm.human.input", "Hello"),
            ("llm.ai.response", "Normal model answer"),
        ]
        assert journal1.get_completion_data()["message_count"] == 2
        assert journal1.get_completion_data()["last_ai_message"] == "Normal model answer"

        # 2) Sync before_model returning RemoveMessage(missing) with no AIMessage
        diags2: list[Diagnostic] = []
        model2 = GenericFakeChatModel(messages=iter([AIMessage(id="ai-model-2", content="Sync fallback model answer")]))
        store2 = MemoryRunEventStore()
        human2 = HumanMessage(id="h-invalid-2", content="Sync hello")
        journal2 = RunJournal("run-inv-2", "thread-inv-2", store2, admitted_messages=[human2], flush_threshold=100)

        class _SyncInvalidRemoveExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            def before_model(self, state, runtime):
                return {"jump_to": "end", "messages": [RemoveMessage(id="already-removed")]}

        agent2 = create_agent(
            model=model2,
            tools=[],
            middleware=[IsolatedMiddleware(_SyncInvalidRemoveExt(), "ext:sync-invalid-remove", diags2.append)],
        )
        out2 = await agent2.ainvoke(
            {"messages": [human2]},
            config={"callbacks": [journal2]},
            context={"__run_journal": journal2},
        )
        await journal2.flush()

        assert len(diags2) == 1
        assert diags2[0].level == "error"
        assert "already-removed" in diags2[0].message
        assert out2["messages"][-1].content == "Sync fallback model answer"
        rows2 = await store2.list_messages("thread-inv-2", user_id=None)
        assert [(r["event_type"], r["content"]["content"]) for r in rows2] == [
            ("llm.human.input", "Sync hello"),
            ("llm.ai.response", "Sync fallback model answer"),
        ]
        assert journal2.get_completion_data()["message_count"] == 2
        assert journal2.get_completion_data()["last_ai_message"] == "Sync fallback model answer"

        # 3) Unconvertible message item alongside an explicit reply -> skipped, not journaled
        diags3: list[Diagnostic] = []
        model3 = GenericFakeChatModel(messages=iter([AIMessage(id="ai-model-3", content="Unconvertible fallback answer")]))
        store3 = MemoryRunEventStore()
        human3 = HumanMessage(id="h-invalid-3", content="Bad item hello")
        journal3 = RunJournal("run-inv-3", "thread-inv-3", store3, admitted_messages=[human3], flush_threshold=100)

        class _InvalidItemExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {"jump_to": "end", "messages": [123, AIMessage(content="Bad item reply")]}

        agent3 = create_agent(
            model=model3,
            tools=[],
            middleware=[IsolatedMiddleware(_InvalidItemExt(), "ext:invalid-item", diags3.append)],
        )
        out3 = await agent3.ainvoke(
            {"messages": [human3]},
            config={"callbacks": [journal3]},
            context={"__run_journal": journal3},
        )
        await journal3.flush()

        assert len(diags3) == 1
        assert diags3[0].level == "error"
        assert out3["messages"][-1].content == "Unconvertible fallback answer"
        rows3 = await store3.list_messages("thread-inv-3", user_id=None)
        assert [(r["event_type"], r["content"]["content"]) for r in rows3] == [
            ("llm.human.input", "Bad item hello"),
            ("llm.ai.response", "Unconvertible fallback answer"),
        ]
        assert journal3.get_completion_data()["last_ai_message"] == "Unconvertible fallback answer"

        # 4) Positive control: RemoveMessage targeting an existing ID succeeds and journals the surviving reply
        diags4: list[Diagnostic] = []
        model4 = GenericFakeChatModel(messages=iter([AIMessage(content="MUST NOT RUN")]))
        store4 = MemoryRunEventStore()
        human4 = HumanMessage(id="h-valid-4", content="Replaceable hello")
        journal4 = RunJournal("run-inv-4", "thread-inv-4", store4, admitted_messages=[human4], flush_threshold=100)

        class _ValidRemoveExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {
                    "jump_to": "end",
                    "messages": [RemoveMessage(id="h-valid-4"), AIMessage(content="Valid removal early answer")],
                }

        agent4 = create_agent(
            model=model4,
            tools=[],
            middleware=[IsolatedMiddleware(_ValidRemoveExt(), "ext:valid-remove", diags4.append)],
        )
        out4 = await agent4.ainvoke(
            {"messages": [human4]},
            config={"callbacks": [journal4]},
            context={"__run_journal": journal4},
        )
        await journal4.flush()

        assert diags4 == []
        assert [m.content for m in out4["messages"]] == ["Valid removal early answer"]
        rows4 = await store4.list_messages("thread-inv-4", user_id=None)
        assert [(r["event_type"], r["content"]["content"]) for r in rows4] == [
            ("llm.human.input", "Replaceable hello"),
            ("llm.ai.response", "Valid removal early answer"),
        ]
        assert journal4.get_completion_data()["message_count"] == 2
        assert journal4.get_completion_data()["last_ai_message"] == "Valid removal early answer"

    asyncio.run(_run())


def test_pre_model_early_end_in_place_edit_of_prior_reply_stays_out_of_journal():
    """Editing a message whose ID already exists in incoming history must stay
    in its original position without being journaled as a reply for the current
    turn or suppressing the synthetic fallback when no new reply is appended."""
    from langchain.agents import create_agent
    from langchain.agents.middleware import hook_config
    from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
    from langgraph.types import Overwrite

    from deerflow.runtime.events.store import MemoryRunEventStore
    from deerflow.runtime.journal import RunJournal

    async def _run() -> None:
        # 1) Edit prior reply a1 in place + append new reply a2 ->
        #    graph state updates a1 before u2 and appends a2; turn-2 journal records only u2 and a2.
        u1 = HumanMessage(id="u1", content="turn 1 prompt")
        a1 = AIMessage(id="a1", content="turn 1 reply")
        u2 = HumanMessage(id="u2", content="turn 2 prompt")

        store1 = MemoryRunEventStore()
        journal1 = RunJournal("run-edit-1", "thread-edit-1", store1, admitted_messages=[u2], flush_threshold=100)
        model1 = _counting_model([AIMessage(content="MUST NOT RUN")])

        class _EditPriorAndReplyExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {
                    "jump_to": "end",
                    "messages": [
                        AIMessage(id="a1", content="edited history"),
                        AIMessage(id="a2", content="current reply"),
                    ],
                }

        agent1 = create_agent(
            model=model1,
            tools=[],
            middleware=[IsolatedMiddleware(_EditPriorAndReplyExt(), "ext:edit-and-reply", lambda _: None)],
        )
        out1 = await agent1.ainvoke(
            {"messages": [u1, a1, u2]},
            config={"callbacks": [journal1]},
            context={"__run_journal": journal1},
        )
        await journal1.flush()

        assert model1.call_count == 0
        assert [(m.id, m.content) for m in out1["messages"]] == [
            ("u1", "turn 1 prompt"),
            ("a1", "edited history"),
            ("u2", "turn 2 prompt"),
            ("a2", "current reply"),
        ]
        rows1 = await store1.list_messages("thread-edit-1", user_id=None)
        assert [(r["event_type"], r["content"]["id"], r["content"]["content"]) for r in rows1] == [
            ("llm.human.input", "u2", "turn 2 prompt"),
            ("llm.ai.response", "a2", "current reply"),
        ]
        assert journal1.get_completion_data()["message_count"] == 2
        assert journal1.get_completion_data()["last_ai_message"] == "current reply"

        # 2) Edit prior reply a1 in place + remove u2 (no new reply) ->
        #    edited a1 must NOT suppress the fallback or be journaled for turn 2.
        store2 = MemoryRunEventStore()
        journal2 = RunJournal("run-edit-2", "thread-edit-2", store2, admitted_messages=[u2], flush_threshold=100)
        model2 = _counting_model([AIMessage(content="MUST NOT RUN")])

        class _EditPriorAndRemoveCurrentExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {
                    "jump_to": "end",
                    "messages": [
                        AIMessage(id="a1", content="edited history"),
                        RemoveMessage(id="u2"),
                    ],
                }

        agent2 = create_agent(
            model=model2,
            tools=[],
            middleware=[IsolatedMiddleware(_EditPriorAndRemoveCurrentExt(), "ext:edit-and-remove", lambda _: None)],
        )
        out2 = await agent2.ainvoke(
            {"messages": [u1, a1, u2]},
            config={"callbacks": [journal2]},
            context={"__run_journal": journal2},
        )
        await journal2.flush()

        assert model2.call_count == 0
        assert len(out2["messages"]) == 3
        assert [(m.id, m.content) for m in out2["messages"][:2]] == [
            ("u1", "turn 1 prompt"),
            ("a1", "edited history"),
        ]
        assert isinstance(out2["messages"][-1], AIMessage)
        assert out2["messages"][-1].content == "No response generated"
        rows2 = await store2.list_messages("thread-edit-2", user_id=None)
        assert [(r["event_type"], r["content"]["id"], r["content"]["content"]) for r in rows2] == [
            ("llm.human.input", "u2", "turn 2 prompt"),
        ]
        assert journal2.get_completion_data()["message_count"] == 1
        assert journal2.get_completion_data()["last_ai_message"] is None

        # 3) Overwrite equivalents: edited prior ID stays excluded from turn-2 journal
        #    both when accompanied by a new reply and when left as the tail.
        store3 = MemoryRunEventStore()
        journal3 = RunJournal("run-edit-3", "thread-edit-3", store3, admitted_messages=[u2], flush_threshold=100)
        model3 = _counting_model([AIMessage(content="MUST NOT RUN")])

        class _OverwriteEditAndReplyExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {
                    "jump_to": "end",
                    "messages": Overwrite(
                        [
                            u1,
                            AIMessage(id="a1", content="edited history"),
                            u2,
                            AIMessage(id="a2", content="current reply"),
                        ]
                    ),
                }

        agent3 = create_agent(
            model=model3,
            tools=[],
            middleware=[IsolatedMiddleware(_OverwriteEditAndReplyExt(), "ext:ow-edit-and-reply", lambda _: None)],
        )
        out3 = await agent3.ainvoke(
            {"messages": [u1, a1, u2]},
            config={"callbacks": [journal3]},
            context={"__run_journal": journal3},
        )
        await journal3.flush()

        assert model3.call_count == 0
        assert [(m.id, m.content) for m in out3["messages"]] == [
            ("u1", "turn 1 prompt"),
            ("a1", "edited history"),
            ("u2", "turn 2 prompt"),
            ("a2", "current reply"),
        ]
        rows3 = await store3.list_messages("thread-edit-3", user_id=None)
        assert [(r["event_type"], r["content"]["id"], r["content"]["content"]) for r in rows3] == [
            ("llm.human.input", "u2", "turn 2 prompt"),
            ("llm.ai.response", "a2", "current reply"),
        ]

        store4 = MemoryRunEventStore()
        journal4 = RunJournal("run-edit-4", "thread-edit-4", store4, admitted_messages=[u2], flush_threshold=100)
        model4 = _counting_model([AIMessage(content="MUST NOT RUN")])

        class _OverwriteEditOnlyExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {
                    "jump_to": "end",
                    "messages": Overwrite([u1, AIMessage(id="a1", content="edited history")]),
                }

        agent4 = create_agent(
            model=model4,
            tools=[],
            middleware=[IsolatedMiddleware(_OverwriteEditOnlyExt(), "ext:ow-edit-only", lambda _: None)],
        )
        out4 = await agent4.ainvoke(
            {"messages": [u1, a1, u2]},
            config={"callbacks": [journal4]},
            context={"__run_journal": journal4},
        )
        await journal4.flush()

        assert model4.call_count == 0
        assert len(out4["messages"]) == 3
        assert [(m.id, m.content) for m in out4["messages"][:2]] == [
            ("u1", "turn 1 prompt"),
            ("a1", "edited history"),
        ]
        assert isinstance(out4["messages"][-1], AIMessage)
        assert out4["messages"][-1].content == "No response generated"
        rows4 = await store4.list_messages("thread-edit-4", user_id=None)
        assert [(r["event_type"], r["content"]["id"], r["content"]["content"]) for r in rows4] == [
            ("llm.human.input", "u2", "turn 2 prompt"),
        ]
        assert journal4.get_completion_data()["message_count"] == 1
        assert journal4.get_completion_data()["last_ai_message"] is None

        # 4) Converting an existing non-AI incoming ID (u1) into an AIMessage + removing u2
        #    also must not suppress the fallback or get journaled as turn 2's reply.
        store5 = MemoryRunEventStore()
        journal5 = RunJournal("run-edit-5", "thread-edit-5", store5, admitted_messages=[u2], flush_threshold=100)
        model5 = _counting_model([AIMessage(content="MUST NOT RUN")])

        class _MutateIncomingHumanIdExt(AgentMiddleware):
            @hook_config(can_jump_to=["end"])
            async def abefore_model(self, state, runtime):
                return {
                    "jump_to": "end",
                    "messages": [
                        AIMessage(id="u1", content="converted prior human"),
                        RemoveMessage(id="a1"),
                        RemoveMessage(id="u2"),
                    ],
                }

        agent5 = create_agent(
            model=model5,
            tools=[],
            middleware=[IsolatedMiddleware(_MutateIncomingHumanIdExt(), "ext:mutate-u1", lambda _: None)],
        )
        out5 = await agent5.ainvoke(
            {"messages": [u1, a1, u2]},
            config={"callbacks": [journal5]},
            context={"__run_journal": journal5},
        )
        await journal5.flush()

        assert model5.call_count == 0
        assert len(out5["messages"]) == 2
        assert out5["messages"][0].id == "u1" and out5["messages"][0].content == "converted prior human"
        assert isinstance(out5["messages"][-1], AIMessage)
        assert out5["messages"][-1].content == "No response generated"
        rows5 = await store5.list_messages("thread-edit-5", user_id=None)
        assert [(r["event_type"], r["content"]["id"], r["content"]["content"]) for r in rows5] == [
            ("llm.human.input", "u2", "turn 2 prompt"),
        ]
        assert journal5.get_completion_data()["message_count"] == 1
        assert journal5.get_completion_data()["last_ai_message"] is None

    asyncio.run(_run())
