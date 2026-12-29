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
