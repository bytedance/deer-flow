"""A deterministic chat model that plays one script per task, for offline runs.

Select it with the experiment's model block::

    model: {name: scripted, use: scripts.benchmark.agent_tasks.scripted_model:ScriptedChatModel, model: scripted}

The trial process names the script in ``$AGENT_TASKS_SCRIPT``. A script is a
YAML file with one list of steps per turn::

    turns:
      - - tool_calls: [{name: read_file, args: {path: /mnt/user-data/uploads/a.csv}}]
        - text: Done.

A step is ``text`` (with optional ``tool_calls``), ``block: true`` (wait until
the run is cancelled) or ``raise``. ``raise: <message>`` fails the call with a
``ScriptError``, an error DeerFlow's model error handling does not recognize.
``raise: {status: 503}`` (optionally with ``code`` and ``message``) fails it the
way a vendor SDK reports an HTTP status, and ``raise: {error: timeout}`` or
``{error: connection}`` the way a transport fails, so a script can make the
Gateway retry, fall back and record a provider failure as it does on a live run.
The Gateway repeats a failed call with the same conversation, so a failing step
fails every time. Add ``times: N`` and the step's ``text`` or ``tool_calls`` to
fail its first N calls and answer the next one: a failure the retry recovers.

The position in the script is read from the conversation, never from the
system prompt or the tool list, because those are what the arms change. Each
response carries the id ``scripted:<turn>:<step>``; the next call continues
after the newest such id in its input. A step past the end of the script,
a missing script, or a call from an undeclared caller raises.

The optional top-level summary answers only the summarization middleware.
It has no position in the lead script. The journal keeps its receipt in
the summary response's metadata, counting optional instruction markers::

    summary:
      text: Fixed synthetic summary
      markers: {heading: "## Instructions"}

A script may set ``position: ledger``. The model then keeps its own record
of the steps it answered instead of reading ``scripted:`` ids from the
conversation, because a middleware under test may drop earlier messages from
the request. A call whose input (roles, contents and tool calls, without
message ids) is the input of the last answered call is a retry of that step
and gets the same step again; any other call gets the step after it. A step
that raised is not answered, so the next call plays it again. Each call is
appended to ``$AGENT_TASKS_SCRIPT_LEDGER`` when that is set, so a grader can
see which step answered which call and which calls were retries.

Usage metadata is estimated from the characters of the input, the bound tool
schemas and the output (four characters per token), so an arm that shrinks the
prompt or the tool list shows lower token counts.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Annotated, Any

import yaml
from deerflow_extension_api import canonical_hash
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError

SCRIPT_ENV = "AGENT_TASKS_SCRIPT"
LEDGER_ENV = "AGENT_TASKS_SCRIPT_LEDGER"
POSITIONS = ("history", "ledger")
ID_PREFIX = "scripted:"
CHARS_PER_TOKEN = 4
_FOREIGN_CALLER_PREFIXES = ("middleware:", "subagent:")


class ScriptError(RuntimeError):
    """The error a step asks for with ``raise: <message>``.

    DeerFlow cannot classify it, so it stands for a model error of unknown cause.
    """


class ScriptFault(ScriptError):
    """The script, or the use of the scripted model, is wrong.

    The script cannot be read, has no step for the call, or an undeclared
    caller asked. That is a fault of the test double and never of the
    agent, so ``grade`` makes the trial an ``eval_error``.
    """


class ScriptedProviderError(Exception):
    """A provider failure a script asks for.

    ``status_code`` and ``code`` are the attributes DeerFlow's model error
    handling reads from a vendor SDK error, so it classifies this one by them.
    """

    def __init__(self, message: str, *, status_code: int, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


# ``raise: {error: <name>}`` raises the built-in transport error of that name.
_TRANSPORT_ERRORS: dict[str, type[Exception]] = {"timeout": TimeoutError, "connection": ConnectionError}
# How often each ``(turn, step)`` has failed in this process. A trial process
# plays one script, and the Gateway may build the model more than once.
_FAILED_CALLS: dict[tuple[int, int], int] = {}
# ``position: ledger``: every call this process answered or failed, in order.
_LEDGER: list[dict[str, Any]] = []


def _is_int(value: Any) -> bool:
    # YAML ``true`` is a bool, and a bool is an int to Python.
    return isinstance(value, int) and not isinstance(value, bool)


def _is_tool_call(call: Any) -> bool:
    if not isinstance(call, dict) or not isinstance(call.get("name"), str) or not call["name"]:
        return False
    return isinstance(call.get("args", {}), dict) and isinstance(call.get("id", ""), str)


def load_script(path: Path) -> list[list[dict[str, Any]]]:
    """The turns of a script; see ``load_script_position`` for how its position is read."""
    return _load(path)[0]


def load_script_position(path: Path) -> str:
    """``history`` (the default) or ``ledger``."""
    return _load(path)[1]


_NonBlank = Annotated[str, Field(pattern=r"\S")]


class _Summary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: _NonBlank
    markers: dict[_NonBlank, _NonBlank] = Field(default_factory=dict)


def _load(path: Path) -> tuple[list[list[dict[str, Any]]], str, _Summary | None]:
    """Read a script, or raise ``ScriptFault`` for one that cannot be played as written.

    ``plan`` loads every script before a trial runs. A script that fails only
    when its step is reached would end the run with a fault of the test double,
    and a grader would have to tell that from a failure of the agent.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise ScriptFault(f"{path}: the script cannot be read: {type(error).__name__}: {error}") from error
    turns = data.get("turns") if isinstance(data, dict) else None
    position = data.get("position", "history") if isinstance(data, dict) else "history"
    if position not in POSITIONS:
        raise ScriptFault(f"{path}: 'position' is one of {', '.join(POSITIONS)}; got {position!r}")
    if not isinstance(turns, list) or not turns or not all(isinstance(turn, list) and turn for turn in turns):
        raise ScriptFault(f"{path}: a script needs 'turns', a non-empty list of non-empty step lists")
    try:
        summary = _Summary.model_validate(data["summary"]) if "summary" in data else None
    except ValidationError as exc:
        raise ScriptFault(f"{path}: 'summary' needs nonblank text and optionally a mapping of marker names to nonblank strings") from exc
    for turn in turns:
        for step in turn:
            if not isinstance(step, dict) or not ({"text", "tool_calls", "block", "raise"} & set(step)):
                raise ScriptFault(f"{path}: every step needs text, tool_calls, block or raise: {step!r}")
            if not isinstance(step.get("text", ""), str):
                raise ScriptFault(f"{path}: 'text' is a string: {step!r}")
            calls = step.get("tool_calls", [])
            if not isinstance(calls, list) or ("tool_calls" in step and not calls) or not all(_is_tool_call(call) for call in calls):
                raise ScriptFault(f"{path}: 'tool_calls' is a non-empty list of calls, each with a 'name', and with 'args' as a mapping when given: {step!r}")
            failure = step.get("raise")
            if isinstance(failure, dict) and not (_is_int(failure.get("status")) or failure.get("error") in _TRANSPORT_ERRORS):
                raise ScriptFault(f"{path}: a raise mapping needs an integer 'status' or 'error' in {sorted(_TRANSPORT_ERRORS)}: {step!r}")
            if isinstance(failure, dict) and "times" in failure and not (_is_int(failure["times"]) and failure["times"] >= 1 and {"text", "tool_calls"} & set(step)):
                raise ScriptFault(f"{path}: 'times' is a positive integer on a step that also has text or tool_calls: {step!r}")
    return turns, position, summary


def _tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def _message_text(message: BaseMessage) -> str:
    content = message.content if isinstance(message.content, str) else json.dumps(message.content, ensure_ascii=False, default=str)
    calls = getattr(message, "tool_calls", None) or []
    return content + (json.dumps(calls, ensure_ascii=False, default=str) if calls else "")


def next_position(messages: list[BaseMessage], script: list[list[dict[str, Any]]]) -> tuple[int, int]:
    """The ``(turn, step)`` that answers ``messages``."""
    for message in reversed(messages):
        message_id = getattr(message, "id", None)
        if message.type == "ai" and isinstance(message_id, str) and message_id.startswith(ID_PREFIX):
            turn, step = (int(part) for part in message_id[len(ID_PREFIX) :].split(":"))
            if step + 1 < len(script[turn]):
                return turn, step + 1
            return turn + 1, 0
    return 0, 0


def input_digest(messages: list[BaseMessage]) -> str:
    """SHA-256 of what a call was asked: roles, contents and tool calls, never message ids."""
    shape = [[message.type, _message_text(message), getattr(message, "tool_call_id", None)] for message in messages]
    return hashlib.sha256(json.dumps(shape, ensure_ascii=False, default=str).encode("utf-8", "surrogatepass")).hexdigest()


def ledger_position(messages: list[BaseMessage], script: list[list[dict[str, Any]]], ledger: list[dict[str, Any]]) -> tuple[int, int, int]:
    """The ``(turn, step, attempt)`` that answers ``messages`` under ``position: ledger``.

    The last answered call is the anchor. The same input again is a retry of
    its step; any other input is the next step. ``attempt`` counts the calls
    this step has had so far, this one included.
    """
    digest = input_digest(messages)
    answered = next((entry for entry in reversed(ledger) if entry["outcome"] == "answered"), None)
    if answered is None:
        turn, step = 0, 0
    elif answered["input_sha256"] == digest:
        turn, step = answered["turn"], answered["step"]
    elif answered["step"] + 1 < len(script[answered["turn"]]):
        turn, step = answered["turn"], answered["step"] + 1
    else:
        turn, step = answered["turn"] + 1, 0
    attempt = 1 + sum(1 for entry in ledger if (entry["turn"], entry["step"]) == (turn, step))
    return turn, step, attempt


def request_tokens(messages: list[BaseMessage]) -> dict[str, int]:
    """How the request that reached the model splits, by the approximation the context guard uses.

    ``system`` is the leading system messages, ``protected`` runs from the last
    user message to the end (what trimming always keeps), ``history`` is the
    rest. A calibration reads these from a ledger; they are counts the model
    side saw, not the guard's own figures.
    """
    from langchain_core.messages.utils import count_tokens_approximately

    head = 0
    while head < len(messages) and messages[head].type == "system":
        head += 1
    tail = next((index for index in range(len(messages) - 1, head - 1, -1) if messages[index].type == "human"), len(messages))
    parts = {"system": messages[:head], "history": messages[head:tail], "protected": messages[tail:]}
    counts = {name: count_tokens_approximately(part) if part else 0 for name, part in parts.items()}
    return {**counts, "total": count_tokens_approximately(messages) if messages else 0}


def _will_fail(turn: int, step: int, spec: dict[str, Any]) -> bool:
    """Whether ``_respond`` raises for this call; the same test it applies."""
    failure = spec.get("raise")
    if failure is None:
        return False
    if not isinstance(failure, dict) or "times" not in failure:
        return True
    return _FAILED_CALLS.get((turn, step), 0) < failure["times"]


def _append_ledger(entry: dict[str, Any]) -> None:
    entry = {"call": len(_LEDGER) + 1, **entry}
    _LEDGER.append(entry)
    path = os.environ.get(LEDGER_ENV)
    if path:
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _summary_markers(prompt: str, markers: dict[str, str]) -> dict[str, int]:
    """Count instruction markers only when the beginning of history is known."""
    # The stock template wraps {messages}. A custom template can insert the
    # middleware's escaped history directly, with a previous summary first.
    boundaries = ("<messages>\n", "<existing_summary>\n", "<new_messages>\n")
    start = min((pos for tag in boundaries if (pos := prompt.find(tag)) >= 0), default=None)
    if start is None:
        return {}
    instructions = prompt[:start]
    return {name: instructions.count(literal) for name, literal in markers.items()}


class ScriptedChatModel(BaseChatModel):
    _script: list[list[dict[str, Any]]] | None = PrivateAttr(default=None)
    _summary: _Summary | None = PrivateAttr(default=None)
    _position: str = PrivateAttr(default="history")
    _tool_chars: int = PrivateAttr(default=0)

    def __init__(self, **kwargs: Any) -> None:
        # The factory forwards the model block (model, max_tokens, ...); none of
        # it changes what a script plays.
        super().__init__(callbacks=kwargs.pop("callbacks", None))

    @property
    def _llm_type(self) -> str:
        return "deerflow-agent-tasks-scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:  # type: ignore[override]
        bound = ScriptedChatModel(callbacks=self.callbacks)
        bound._script = self._script
        bound._summary = self._summary
        bound._position = self._position
        bound._tool_chars = sum(len(json.dumps(convert_to_openai_tool(tool), ensure_ascii=False, default=str)) for tool in tools)
        return bound

    def _load(self) -> list[list[dict[str, Any]]]:
        if self._script is None:
            path = os.environ.get(SCRIPT_ENV)
            if not path:
                raise ScriptFault(f"ScriptedChatModel needs ${SCRIPT_ENV}; the trial process sets it to the task's script")
            if not Path(path).is_file():
                raise ScriptFault(f"no script at {path}")
            self._script, self._position, self._summary = _load(Path(path))
        return self._script

    def _play(self, messages: list[BaseMessage], run_manager: Any) -> ChatResult | None:
        callers = [tag for tag in getattr(run_manager, "tags", None) or [] if isinstance(tag, str) and tag.startswith(_FOREIGN_CALLER_PREFIXES)]
        if callers:
            metadata = getattr(run_manager, "metadata", None) or {}
            if callers == ["middleware:summarize"] and metadata.get("lc_source") == "summarization":
                self._load()
                if self._summary is not None:
                    return self._summarize(messages, self._summary)
            raise ScriptFault(f"the scripted model plays the lead agent only; {callers[0]} called it")
        script = self._load()
        if self._position == "ledger":
            turn, step, attempt = ledger_position(messages, script, _LEDGER)
        else:
            (turn, step), attempt = next_position(messages, script), None
        if turn >= len(script):
            raise ScriptFault(f"the script has {len(script)} turns; a call asked for turn {turn + 1}")
        spec = script[turn][step]
        if attempt is not None:
            outcome = "blocked" if spec.get("block") else ("raised" if _will_fail(turn, step, spec) else "answered")
            _append_ledger({"turn": turn, "step": step, "attempt": attempt, "input_sha256": input_digest(messages), "messages": len(messages), "tokens": request_tokens(messages), "outcome": outcome})
        return None if spec.get("block") else self._respond(messages, turn, step, spec)

    def _summarize(self, messages: list[BaseMessage], summary: _Summary) -> ChatResult:
        if len(messages) != 1 or messages[0].type != "human" or not isinstance(messages[0].content, str):
            raise ScriptFault("middleware:summarize needs one rendered text prompt")
        prompt = messages[0].content
        receipt = {
            "input_sha256": canonical_hash(prompt),
            "output_sha256": canonical_hash(summary.text),
            "markers": _summary_markers(prompt, summary.markers),
        }
        return self._result(messages, AIMessage(content=summary.text, response_metadata={"scripted_summary": receipt}))

    def _respond(self, messages: list[BaseMessage], turn: int, step: int, spec: dict[str, Any]) -> ChatResult:
        if "raise" in spec:
            failure = spec["raise"]
            if not isinstance(failure, dict):
                raise ScriptError(str(failure))
            failed = _FAILED_CALLS.get((turn, step), 0)
            if "times" not in failure or failed < failure["times"]:
                _FAILED_CALLS[(turn, step)] = failed + 1
                message = str(failure.get("message") or "scripted provider failure")
                if failure.get("error") in _TRANSPORT_ERRORS:
                    raise _TRANSPORT_ERRORS[failure["error"]](message)
                raise ScriptedProviderError(message, status_code=failure["status"], code=failure.get("code"))
        calls = [{"name": call["name"], "args": call.get("args", {}), "id": f"call_{turn}_{step}_{index}", "type": "tool_call"} for index, call in enumerate(spec.get("tool_calls") or [])]
        message = AIMessage(content=spec.get("text", ""), tool_calls=calls, id=f"{ID_PREFIX}{turn}:{step}")
        return self._result(messages, message)

    def _result(self, messages: list[BaseMessage], message: AIMessage) -> ChatResult:
        input_tokens = _tokens("".join(_message_text(item) for item in messages)) + math.ceil(self._tool_chars / CHARS_PER_TOKEN)
        output_tokens = max(1, _tokens(_message_text(message)))
        message.usage_metadata = {"input_tokens": input_tokens, "output_tokens": output_tokens, "total_tokens": input_tokens + output_tokens}
        message.response_metadata.update(model_name="scripted", finish_reason="tool_calls" if message.tool_calls else "stop")
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        result = self._play(messages, run_manager)
        if result is None:
            raise ScriptFault("a blocking step needs the async path")
        return result

    async def _agenerate(self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        result = self._play(messages, run_manager)
        if result is None:
            # Holds the run open until it is cancelled; the cancellation ends the wait.
            return await asyncio.get_running_loop().create_future()
        return result
