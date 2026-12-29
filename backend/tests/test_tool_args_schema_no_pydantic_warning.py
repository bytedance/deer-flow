"""Regression test: tool args schemas must not emit Pydantic serialization warnings.

DeerFlow tools annotate their runtime parameter as ``Runtime``
(``deerflow.tools.types.Runtime`` = ``ToolRuntime[dict[str, Any], ThreadState]``)
so the LangChain tool framework injects the runtime automatically.
When the inner ``Runtime.context`` field is left as the unbound ``ContextT``
TypeVar (default ``None``), Pydantic's ``model_dump()`` on the auto-generated
args schema emits a ``PydanticSerializationUnexpectedValue`` warning on every
tool call because the actual context DeerFlow installs is a dict. Using the
``Runtime`` alias (which binds the context to ``dict[str, Any]``) keeps
Pydantic's serialization expectations aligned with reality.
"""

from __future__ import annotations

import pytest
from jsonschema import Draft202012Validator
from langchain.tools import ToolRuntime
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from deerflow.approvals.policy import tool_descriptor
from deerflow.constants import READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE, WRITE_ELISION_PLACEHOLDER_TEMPLATE
from deerflow.sandbox.tools import (
    str_replace_tool,
)


def _make_runtime(context: dict) -> ToolRuntime:
    return ToolRuntime(
        state={"sandbox": {"sandbox_id": "local"}, "thread_data": {}},
        context=context,
        config={"configurable": {"thread_id": context.get("thread_id", "thread-1")}},
        stream_writer=lambda _: None,
        tools=[],
        tool_call_id="call-1",
        store=None,
    )


@pytest.mark.parametrize(
    ("args", "valid"),
    [
        ({"old_str": "a", "new_str": ""}, True),
        ({"old_str": "", "new_str": "b", "replace_all": False}, True),
        ({"old_str": "a", "new_str": "b", "replace_all": True}, True),
        ({"edits": [{"old_str": "a", "new_str": ""}]}, True),
        ({"edits": [{"old_str": "a", "new_str": "Note: " + WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=12)}]}, True),
        ({}, False),
        ({"edits": None}, False),
        ({"edits": []}, False),
        ({"edits": {"old_str": "a", "new_str": "b"}}, False),
        ({"edits": [{"old_str": "a"}]}, False),
        ({"edits": [{"old_str": "", "new_str": "b"}]}, False),
        ({"edits": [{"old_str": "a", "new_str": 1}]}, False),
        ({"edits": [{"old_str": "a", "new_str": "b", "replace_all": True}]}, False),
        ({"edits": [{"old_str": "a", "new_str": "b"}], "old_str": "a"}, False),
        ({"edits": [{"old_str": "a", "new_str": "b"}], "new_str": "b"}, False),
        ({"edits": [{"old_str": "a", "new_str": "b"}], "replace_all": False}, False),
        ({"old_str": "a"}, False),
        ({"old_str": None, "new_str": "b"}, False),
        ({"old_str": "a", "new_str": None}, False),
        ({"old_str": "a", "new_str": "b", "replace_all": None}, False),
        ({"old_str": "a", "new_str": "b", "replace_all": "true"}, False),
        ({"old_str": "a", "new_str": "b", "unknown": True}, False),
        ({"old_str": "a", "new_str": WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=12)}, False),
        ({"edits": [{"old_str": "a", "new_str": "\t" + READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=12, tool_name="str_replace") + "\n"}]}, False),
    ],
)
def test_str_replace_argument_contract_matches_model_approval_and_execution(args, valid):
    payload = {"path": "/tmp/x", **args}
    model_schema = convert_to_openai_tool(str_replace_tool)["function"]["parameters"]
    approval_schema = tool_descriptor(str_replace_tool)["schema"]
    assert Draft202012Validator(model_schema).is_valid(payload) is valid
    assert Draft202012Validator(approval_schema).is_valid(payload) is valid

    execution_payload = {**payload, "runtime": _make_runtime({"thread_id": "test"})}
    if valid:
        assert str_replace_tool.args_schema.model_validate(execution_payload).model_dump(exclude_unset=True, exclude={"runtime"}) == payload
    else:
        with pytest.raises(ValidationError):
            str_replace_tool.args_schema.model_validate(execution_payload)
