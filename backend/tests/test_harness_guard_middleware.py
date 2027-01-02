"""Unit tests for HarnessGuardMiddleware."""

import ast
import json
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from support.str_replace import WORKSPACE, edit_agent
from support.str_replace import batch_file as batch_file

from deerflow.agents.middlewares.harness_guard_middleware import (
    HARNESS_GUARD_KEY,
    HarnessGuardMiddleware,
    classify_tool_error,
    verify_content_syntax,
)
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.config.harness_guard_config import HarnessGuardConfig


def _make_request(
    name: str,
    args: dict,
    tool_call_id: str = "call-1",
    thread_id: str | None = "t-1",
    run_id: str | None = "r-1",
):
    runtime = MagicMock()
    if thread_id is not None or run_id is not None:
        ctx: dict[str, str] = {}
        if thread_id is not None:
            ctx["thread_id"] = thread_id
        if run_id is not None:
            ctx["run_id"] = run_id
        runtime.context = ctx
    else:
        runtime.context = None
    return ToolCallRequest(
        tool_call={"name": name, "args": args, "id": tool_call_id},
        tool=None,
        state={"messages": []},
        runtime=runtime,
    )


def _imported_syntax_error(line: int, source: str, message: str) -> str:
    """CPython 3.12 output when ``main.py`` imports a module that fails to parse."""
    return f'Traceback (most recent call last):\n  File "/mnt/user-data/workspace/main.py", line 1, in <module>\n    import helpers\n  File "/mnt/user-data/workspace/helpers.py", line {line}\n    {source}\n    ^\nSyntaxError: {message}'


class TestErrorClassification:
    def test_module_not_found(self):
        err = "ModuleNotFoundError: No module named 'scipy'"
        sig = classify_tool_error(err)
        assert sig is not None
        assert sig.category == "MODULE_NOT_FOUND"
        assert sig.entity == "scipy"
        assert "scipy" in sig.targeted_hint

    def test_import_error(self):
        err = "ImportError: cannot import name 'FastTensor' from 'torch'"
        sig = classify_tool_error(err)
        assert sig is not None
        assert sig.category == "MODULE_NOT_FOUND"
        assert sig.entity == "torch"

    def test_command_not_found(self):
        err_linux = "bash: line 1: ffmpeg: command not found"
        sig1 = classify_tool_error(err_linux)
        assert sig1 is not None
        assert sig1.category == "COMMAND_NOT_FOUND"
        assert sig1.entity == "ffmpeg"

        err_win = "'ripgrep' 不是内部或外部命令"
        sig2 = classify_tool_error(err_win)
        assert sig2 is not None
        assert sig2.category == "COMMAND_NOT_FOUND"
        assert sig2.entity == "ripgrep"

    def test_file_not_found(self):
        err_py = "FileNotFoundError: [Errno 2] No such file or directory: 'configs/model.yaml'"
        sig1 = classify_tool_error(err_py)
        assert sig1 is not None
        assert sig1.category == "FILE_NOT_FOUND"
        assert sig1.entity == "configs/model.yaml"

        err_sh = "cat: missing_data.csv: No such file or directory"
        sig2 = classify_tool_error(err_sh)
        assert sig2 is not None
        assert sig2.category == "FILE_NOT_FOUND"
        assert sig2.entity == "missing_data.csv"

    def test_syntax_error(self):
        err = 'SyntaxError: invalid syntax  File "app.py", line 42'
        sig = classify_tool_error(err)
        assert sig is not None
        assert sig.category == "SYNTAX_ERROR"
        assert sig.entity == "42"

    def test_syntax_error_in_imported_module_reports_its_line(self):
        sig = classify_tool_error(_imported_syntax_error(8, "def broken(:", "invalid syntax"))
        assert sig is not None
        assert sig.signature == "SYNTAX_ERROR:line_8"

    def test_syntax_error_ignores_frame_text_in_the_source_line(self):
        err = '  File "/mnt/user-data/workspace/bad.py", line 8\n    x = (\'File "fake.py", line 99\' 1)\n         ^^^^^^^^^^^^^^^^^^^^^^^^^^^\nSyntaxError: invalid syntax. Perhaps you forgot a comma?'
        sig = classify_tool_error(err)
        assert sig is not None
        assert sig.signature == "SYNTAX_ERROR:line_8"

    def test_permission_denied(self):
        err = "PermissionError: [Errno 13] Permission denied: '/var/run/docker.sock'"
        sig = classify_tool_error(err)
        assert sig is not None
        assert sig.category == "PERMISSION_DENIED"
        assert sig.entity == "/var/run/docker.sock"

    def test_port_in_use(self):
        err = "OSError: [Errno 98] Address already in use"
        sig = classify_tool_error(err)
        assert sig is not None
        assert sig.category == "PORT_IN_USE"

    def test_normal_output_returns_none(self):
        output = "Process completed successfully. Rows processed: 1000."
        assert classify_tool_error(output) is None


class TestSyntaxVerification:
    def test_valid_python(self):
        code = "def hello():\n    return 42\n"
        assert verify_content_syntax("script.py", code) is None

    def test_invalid_python(self):
        bad_code = "def hello(\nreturn 42\n"
        err = verify_content_syntax("script.py", bad_code)
        assert err is not None
        assert "syntax error" in err.lower()

    def test_valid_json(self):
        content = '{"name": "test", "count": 10}'
        assert verify_content_syntax("data.json", content) is None

    def test_invalid_json(self):
        content = '{"name": "test", trailing}'
        err = verify_content_syntax("data.json", content)
        assert err is not None
        assert "JSON" in err

    def test_syntax_with_null_bytes(self):
        err = verify_content_syntax("evil.py", "print('hello')\x00")
        assert err is not None
        assert "error" in err.lower()

    def test_untracked_extension(self):
        content = "arbitrary text content"
        assert verify_content_syntax("notes.txt", content) is None


class TestHarnessGuardMiddleware:
    def test_write_file_not_syntax_gated_to_preserve_chunking(self):
        """write_file is never syntax-gated to preserve native append and multi-chunk write flows."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(block_on_syntax_error=True))
        # Incomplete or invalid syntax in write_file must pass straight to the handler
        req_py = _make_request("write_file", {"path": "main.py", "content": "def incomplete(:"})
        req_json = _make_request("write_file", {"path": "data.json", "content": "{broken json"})

        def dummy_handler(r):
            return ToolMessage(content="File written", tool_call_id=r.tool_call["id"], name="write_file")

        res_py = middleware.wrap_tool_call(req_py, dummy_handler)
        assert res_py.content == "File written"
        assert res_py.status != "error"

        res_json = middleware.wrap_tool_call(req_json, dummy_handler)
        assert res_json.content == "File written"
        assert res_json.status != "error"

    def test_str_replace_skips_when_write_verify_syntax_false_by_default(self):
        """When write_verify_syntax is default (False), syntax verification is skipped."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig())
        req = _make_request(
            "str_replace",
            {"path": "module.py", "old_str": "return 42", "new_str": "return ("},
        )

        def dummy_handler(r):
            return ToolMessage(content="Replaced", tool_call_id=r.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            return_value="def foo():\n    return 42\n",
        ):
            res = middleware.wrap_tool_call(req, dummy_handler)
        assert res.content == "Replaced"
        assert res.status != "error"

    def test_str_replace_skips_when_block_on_syntax_error_false(self):
        """When block_on_syntax_error is False, pre-execution verification is skipped without blocking."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=False))
        req = _make_request(
            "str_replace",
            {"path": "module.py", "old_str": "return 42", "new_str": "return ("},
        )

        def dummy_handler(r):
            return ToolMessage(content="Replaced", tool_call_id=r.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            return_value="def foo():\n    return 42\n",
        ):
            res = middleware.wrap_tool_call(req, dummy_handler)
        assert res.content == "Replaced"
        assert res.status != "error"

    def test_str_replace_syntax_validation(self):
        """str_replace on .py that introduces broken syntax is blocked."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
        req = _make_request(
            "str_replace",
            {"path": "module.py", "old_str": "return 42", "new_str": "return ("},
        )

        def dummy_handler(r):
            return ToolMessage(content="Replaced", tool_call_id=r.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            return_value="def foo():\n    return 42\n",
        ):
            res = middleware.wrap_tool_call(req, dummy_handler)

        assert isinstance(res, ToolMessage)
        assert res.status == "error"
        assert "WRITE BLOCKED" in res.content
        assert TOOL_META_KEY in res.additional_kwargs

    def test_str_replace_json_syntax_validation(self):
        """str_replace on .json that introduces broken syntax is blocked."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
        req = _make_request(
            "str_replace",
            {"path": "config.json", "old_str": '"port": 80', "new_str": '"port": '},
        )

        def dummy_handler(r):
            return ToolMessage(content="Replaced", tool_call_id=r.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            return_value='{\n  "port": 80\n}\n',
        ):
            res = middleware.wrap_tool_call(req, dummy_handler)

        assert isinstance(res, ToolMessage)
        assert res.status == "error"
        assert "WRITE BLOCKED" in res.content
        assert "Invalid JSON" in res.content

    def test_str_replace_valid_passes(self):
        """str_replace on .py that produces valid syntax passes cleanly."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
        req = _make_request(
            "str_replace",
            {"path": "module.py", "old_str": "return 42", "new_str": "return 100"},
        )

        def dummy_handler(r):
            return ToolMessage(content="Replaced successfully", tool_call_id=r.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            return_value="def foo():\n    return 42\n",
        ):
            res = middleware.wrap_tool_call(req, dummy_handler)

        assert res.status != "error"
        assert res.content == "Replaced successfully"

    def test_str_replace_crlf_normalization_repro(self):
        """CRLF file with LF old_str must be normalized before matching so syntax errors are not bypassed."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
        crlf_file = "def foo():\r\n    return 42\r\n"
        req = _make_request(
            "str_replace",
            {"path": "module.py", "old_str": "    return 42\n", "new_str": "    return (\n"},
        )

        def dummy_handler(r):
            return ToolMessage(content="Replaced", tool_call_id=r.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            return_value=crlf_file,
        ):
            res = middleware.wrap_tool_call(req, dummy_handler)

        assert isinstance(res, ToolMessage)
        assert res.status == "error"
        assert "WRITE BLOCKED" in res.content

    def test_str_replace_across_mixed_endings_is_verified(self):
        """A ranged-read old_str spanning CRLF and LF lines is spliced and checked too."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
        mixed_file = "def foo():\r\n    x = 1\n    return x\r\n"
        req = _make_request(
            "str_replace",
            {"path": "module.py", "old_str": "def foo():\n    x = 1\n    return x", "new_str": "def foo(:\n    return 1"},
        )

        def dummy_handler(r):
            return ToolMessage(content="Replaced", tool_call_id=r.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            return_value=mixed_file,
        ):
            res = middleware.wrap_tool_call(req, dummy_handler)

        assert isinstance(res, ToolMessage)
        assert res.status == "error"
        assert "WRITE BLOCKED" in res.content

    def test_an_empty_old_str_is_not_checked_as_an_insertion(self):
        """str_replace makes no change for an empty old_str, so nothing is spliced in front of the file."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
        req = _make_request("str_replace", {"path": "module.py", "old_str": "", "new_str": "def broken(:"})

        def dummy_handler(r):
            return ToolMessage(content="OK", tool_call_id=r.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            return_value="x = 1\r\n",
        ):
            res = middleware.wrap_tool_call(req, dummy_handler)

        assert res.content == "OK"

    @settings(max_examples=200, deadline=None)
    @given(
        content=st.lists(st.sampled_from(["x = 1", "y", "\r\n", "\n", "\r"]), max_size=12).map("".join),
        data=st.data(),
        new_str=st.lists(st.sampled_from(["z", "\n", "\r\n"]), max_size=3).map("".join),
        replace_all=st.booleans(),
    )
    def test_str_replace_check_sees_the_bytes_str_replace_writes(self, tmp_path_factory, content, data, new_str, replace_all):
        """The syntax check runs on the same splice that str_replace writes, for any mix of endings."""
        from deerflow.sandbox.local.local_sandbox import LocalSandbox
        from deerflow.sandbox.tools import str_replace_tool

        start = data.draw(st.integers(0, len(content)))
        # A snippet as stored, or as a ranged read shows it (CRLF read as LF).
        old_str = data.draw(st.sampled_from([content, content.replace("\r\n", "\n")]))[start : data.draw(st.integers(start, len(content)))]
        root = tmp_path_factory.mktemp("guard")
        (root / "outputs").mkdir()
        target = root / "outputs" / "module.py"
        target.write_bytes(content.encode())
        runtime = MagicMock()
        runtime.context = {"thread_id": "t-1"}
        runtime.state = {"sandbox": {"sandbox_id": "local:t-1"}, "thread_data": {"workspace_path": str(root), "uploads_path": str(root), "outputs_path": str(root / "outputs")}}
        args = {"path": "/mnt/user-data/outputs/module.py", "old_str": old_str, "new_str": new_str, "replace_all": replace_all}
        request = ToolCallRequest(tool_call={"name": "str_replace", "args": args, "id": "call-1"}, tool=None, state={"messages": []}, runtime=runtime)
        checked: list[str] = []

        def record(path, text):
            checked.append(text)
            return None

        def handler(req):
            return ToolMessage(content=str_replace_tool.func(runtime=runtime, description="d", **req.tool_call["args"]), tool_call_id="call-1", name="str_replace")

        with (
            patch("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda _runtime: LocalSandbox("t-1")),
            patch("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda _runtime: None),
            patch("deerflow.agents.middlewares.harness_guard_middleware.verify_content_syntax", record),
        ):
            result = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True)).wrap_tool_call(request, handler)

        if result.content == "OK" and old_str:
            # checked[0] is the file as read, checked[1] the splice.
            assert checked == [content, target.read_bytes().decode()]
        else:
            assert target.read_bytes() == content.encode()

    def test_file_backed_progressive_repair_python(self, tmp_path):
        """Start with two Python syntax errors (missing colons).
        The first edit must reach disk while the other error remains;
        after the second edit, the file must parse cleanly.
        """
        py_file = tmp_path / "calc.py"
        initial_content = "def add(a, b)\n    return a + b\n\ndef sub(a, b)\n    return a - b\n"
        py_file.write_text(initial_content, encoding="utf-8")

        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))

        def file_handler(req: ToolCallRequest):
            args = req.tool_call["args"]
            content = py_file.read_text(encoding="utf-8")
            old_str = args["old_str"]
            new_str = args["new_str"]
            assert old_str in content
            py_file.write_text(content.replace(old_str, new_str, 1), encoding="utf-8")
            return ToolMessage(content="Replaced successfully", tool_call_id=req.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            side_effect=lambda runtime, path: py_file.read_text(encoding="utf-8"),
        ):
            # Edit 1: Fix first function header. File still has syntax error in second function.
            req1 = _make_request(
                "str_replace",
                {"path": str(py_file), "old_str": "def add(a, b)\n", "new_str": "def add(a, b):\n"},
            )
            res1 = middleware.wrap_tool_call(req1, file_handler)
            assert res1.status != "error"
            assert res1.content == "Replaced successfully"

            content_after_1 = py_file.read_text(encoding="utf-8")
            assert "def add(a, b):" in content_after_1
            assert "def sub(a, b)\n" in content_after_1
            assert verify_content_syntax("calc.py", content_after_1) is not None

            # Edit 2: Fix second function header.
            req2 = _make_request(
                "str_replace",
                {"path": str(py_file), "old_str": "def sub(a, b)\n", "new_str": "def sub(a, b):\n"},
            )
            res2 = middleware.wrap_tool_call(req2, file_handler)
            assert res2.status != "error"
            assert res2.content == "Replaced successfully"

            content_after_2 = py_file.read_text(encoding="utf-8")
            assert "def sub(a, b):" in content_after_2
            assert verify_content_syntax("calc.py", content_after_2) is None

            # Edit 3 (Negative test): Now that file is valid, introducing broken syntax is blocked!
            req3 = _make_request(
                "str_replace",
                {"path": str(py_file), "old_str": "return a + b", "new_str": "return a + ("},
            )
            res3 = middleware.wrap_tool_call(req3, file_handler)
            assert isinstance(res3, ToolMessage)
            assert res3.status == "error"
            assert "WRITE BLOCKED" in res3.content
            assert py_file.read_text(encoding="utf-8") == content_after_2

    def test_file_backed_progressive_repair_json(self, tmp_path):
        """Start with two JSON syntax errors.
        The first edit must reach disk while the other error remains;
        after the second edit, the file must parse cleanly.
        """
        json_file = tmp_path / "data.json"
        initial_content = '{\n  "first": ,\n  "second": \n}\n'
        json_file.write_text(initial_content, encoding="utf-8")

        middleware = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))

        def file_handler(req: ToolCallRequest):
            args = req.tool_call["args"]
            content = json_file.read_text(encoding="utf-8")
            old_str = args["old_str"]
            new_str = args["new_str"]
            assert old_str in content
            json_file.write_text(content.replace(old_str, new_str, 1), encoding="utf-8")
            return ToolMessage(content="Replaced successfully", tool_call_id=req.tool_call["id"], name="str_replace")

        with patch(
            "deerflow.agents.middlewares.harness_guard_middleware.read_current_file_content",
            side_effect=lambda runtime, path: json_file.read_text(encoding="utf-8"),
        ):
            # Edit 1: Fix first key
            req1 = _make_request(
                "str_replace",
                {"path": str(json_file), "old_str": '"first": ,', "new_str": '"first": 1,'},
            )
            res1 = middleware.wrap_tool_call(req1, file_handler)
            assert res1.status != "error"

            content_after_1 = json_file.read_text(encoding="utf-8")
            assert '"first": 1,' in content_after_1
            assert verify_content_syntax("data.json", content_after_1) is not None

            # Edit 2: Fix second key
            req2 = _make_request(
                "str_replace",
                {"path": str(json_file), "old_str": '"second": ', "new_str": '"second": 2'},
            )
            res2 = middleware.wrap_tool_call(req2, file_handler)
            assert res2.status != "error"

            content_after_2 = json_file.read_text(encoding="utf-8")
            assert verify_content_syntax("data.json", content_after_2) is None

            # Edit 3 (Negative test): Now that JSON is valid, introducing broken syntax is blocked!
            req3 = _make_request(
                "str_replace",
                {"path": str(json_file), "old_str": '"first": 1', "new_str": '"first": '},
            )
            res3 = middleware.wrap_tool_call(req3, file_handler)
            assert isinstance(res3, ToolMessage)
            assert res3.status == "error"
            assert "WRITE BLOCKED" in res3.content
            assert json_file.read_text(encoding="utf-8") == content_after_2

    def test_successful_tool_call_with_error_text_not_misclassified(self):
        """Successful tool call (e.g. read_file of troubleshooting guide) must not be treated as failure."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(targeted_hints_enabled=True))
        req = _make_request("read_file", {"path": "troubleshooting.md"})
        doc_content = "Example error:\nModuleNotFoundError: No module named 'numpy'\nFix with pip install numpy"

        def dummy_handler(r):
            return ToolMessage(
                content=doc_content,
                tool_call_id=r.tool_call["id"],
                name="read_file",
                status="success",
                additional_kwargs={"deerflow_tool_meta": {"status": "success"}},
            )

        res1 = middleware.wrap_tool_call(req, dummy_handler)
        assert "[HARNESS GUARD]" not in res1.content
        assert res1.status == "success"

        res2 = middleware.wrap_tool_call(req, dummy_handler)
        assert "CRITICAL REPETITION" not in res2.content
        assert res2.status == "success"

    def test_multimodal_list_content_preserved(self):
        """When ToolMessage content is a list of blocks, hints are appended as text blocks rather than stringifying."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig())
        req = _make_request("bash", {"command": "fetch_plot.sh"})

        image_block = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo"}}
        text_block = {"type": "text", "text": "Traceback:\nModuleNotFoundError: No module named 'matplotlib'"}

        def handler(r):
            return ToolMessage(
                content=[text_block, image_block],
                tool_call_id=r.tool_call["id"],
                name="bash",
                status="error",
            )

        res = middleware.wrap_tool_call(req, handler)
        assert isinstance(res.content, list)
        assert len(res.content) == 3
        assert res.content[0] == text_block
        assert res.content[1] == image_block
        assert res.content[2]["type"] == "text"
        assert "[HARNESS GUARD]" in res.content[2]["text"]
        assert "matplotlib" in res.content[2]["text"]

    def test_cross_thread_isolation_no_poisoning(self):
        """Context-less requests from different runtimes do not share history deque."""
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(max_repeated_error_signatures=2))

        # Runtime A experiences an error
        req_a = _make_request("bash", {"command": "cmd_a"}, thread_id=None, run_id=None)
        res_a = middleware.wrap_tool_call(
            req_a,
            lambda r: ToolMessage(
                content="ModuleNotFoundError: No module named 'isolated_pkg'",
                tool_call_id=r.tool_call["id"],
                name="bash",
                status="error",
            ),
        )
        assert "CRITICAL REPETITION" not in res_a.content

        # Runtime B experiences the same error in its first call
        req_b = _make_request("bash", {"command": "cmd_b"}, thread_id=None, run_id=None)
        res_b = middleware.wrap_tool_call(
            req_b,
            lambda r: ToolMessage(
                content="ModuleNotFoundError: No module named 'isolated_pkg'",
                tool_call_id=r.tool_call["id"],
                name="bash",
                status="error",
            ),
        )
        # Because Runtime A and Runtime B are distinct, B must NOT see A's history
        assert "CRITICAL REPETITION" not in res_b.content

    def test_targeted_hint_injection_on_error(self):
        middleware = HarnessGuardMiddleware(HarnessGuardConfig())
        req = _make_request("bash", {"command": "python test.py"})

        def error_handler(r):
            return ToolMessage(
                content="Traceback (most recent call last):\nModuleNotFoundError: No module named 'pandas'",
                tool_call_id=r.tool_call["id"],
                name="bash",
                status="error",
            )

        res = middleware.wrap_tool_call(req, error_handler)
        assert "[HARNESS GUARD]" in res.content
        assert "pandas" in res.content
        assert HARNESS_GUARD_KEY in res.additional_kwargs
        assert res.additional_kwargs[HARNESS_GUARD_KEY]["error_signature"] == "MODULE_NOT_FOUND:pandas"

    def test_consecutive_repetition_warning(self):
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(max_repeated_error_signatures=2))
        req = _make_request("bash", {"command": "python script.py"})

        def error_handler(r):
            return ToolMessage(
                content="ModuleNotFoundError: No module named 'fastapi'",
                tool_call_id=r.tool_call["id"],
                name="bash",
                status="error",
            )

        # Call 1: Normal targeted hint
        res1 = middleware.wrap_tool_call(req, error_handler)
        assert "CRITICAL REPETITION" not in res1.content

        # Call 2: Consecutive identical error signature -> Triggers CRITICAL REPETITION warning
        res2 = middleware.wrap_tool_call(req, error_handler)
        assert "CRITICAL REPETITION" in res2.content
        assert "has occurred 2 times consecutively" in res2.content

    def test_different_syntax_errors_in_imported_module_are_not_a_repetition(self):
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(max_repeated_error_signatures=2))
        req = _make_request("bash", {"command": "python main.py"})
        outputs = iter(
            [
                _imported_syntax_error(8, "def broken(:", "invalid syntax"),
                _imported_syntax_error(11, "2", "invalid syntax. Perhaps you forgot a comma?"),
            ]
        )

        def error_handler(r):
            return ToolMessage(content=next(outputs), tool_call_id=r.tool_call["id"], name="bash", status="error")

        res1 = middleware.wrap_tool_call(req, error_handler)
        res2 = middleware.wrap_tool_call(req, error_handler)
        assert "SyntaxError detected at line 8" in res1.content
        assert "SyntaxError detected at line 11" in res2.content
        assert "CRITICAL REPETITION" not in res2.content

    def test_alternating_oscillation_detection(self):
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(detect_alternating_loops=True))

        # Simulate A -> B -> A -> B loop where both tools fail
        req_a1 = _make_request("bash", {"command": "cat output.txt"}, thread_id="t-osc", run_id="r-osc")
        _ = middleware.wrap_tool_call(
            req_a1,
            lambda r: ToolMessage(
                content="cat: output.txt: No such file or directory",
                tool_call_id=r.tool_call["id"],
                name="bash",
                status="error",
            ),
        )

        req_b1 = _make_request("read_file", {"path": "output.txt"}, thread_id="t-osc", run_id="r-osc")
        _ = middleware.wrap_tool_call(
            req_b1,
            lambda r: ToolMessage(
                content="FileNotFoundError: [Errno 2] No such file or directory: 'output.txt'",
                tool_call_id=r.tool_call["id"],
                name="read_file",
                status="error",
            ),
        )

        req_a2 = _make_request("bash", {"command": "cat ./output.txt"}, thread_id="t-osc", run_id="r-osc")
        _ = middleware.wrap_tool_call(
            req_a2,
            lambda r: ToolMessage(
                content="cat: ./output.txt: No such file or directory",
                tool_call_id=r.tool_call["id"],
                name="bash",
                status="error",
            ),
        )

        req_b2 = _make_request("read_file", {"path": "./output.txt"}, thread_id="t-osc", run_id="r-osc")
        res_b2 = middleware.wrap_tool_call(
            req_b2,
            lambda r: ToolMessage(
                content="FileNotFoundError: [Errno 2] No such file or directory: './output.txt'",
                tool_call_id=r.tool_call["id"],
                name="read_file",
                status="error",
            ),
        )

        assert "OSCILLATION DETECTED" in res_b2.content
        assert "between 'bash' and 'read_file'" in res_b2.content

    def test_successful_result_that_ends_an_alternating_loop_is_not_rewritten(self):
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(detect_alternating_loops=True))
        failures = [
            ("web_fetch", "Error: upstream returned 503"),
            ("bash", "boom\nExit Code: 1"),
            ("web_fetch", "Error: upstream returned 503"),
        ]
        for index, (name, content) in enumerate(failures):
            middleware.wrap_tool_call(
                _make_request(name, {}, tool_call_id=f"call-{index}", thread_id="t-osc-ok", run_id="r-osc-ok"),
                lambda r, name=name, content=content: ToolMessage(content=content, tool_call_id=r.tool_call["id"], name=name, status="error"),
            )

        payload = '{"rows": 3, "ok": true}'
        result = middleware.wrap_tool_call(
            _make_request("bash", {}, tool_call_id="call-ok", thread_id="t-osc-ok", run_id="r-osc-ok"),
            lambda r: ToolMessage(content=payload, tool_call_id=r.tool_call["id"], name="bash"),
        )

        assert result.content == payload
        assert json.loads(result.content) == {"rows": 3, "ok": True}
        assert HARNESS_GUARD_KEY not in result.additional_kwargs

    @pytest.mark.parametrize(
        "outcomes",
        [
            pytest.param([True, True, False, True], id="success-before-the-failure"),
            pytest.param([True, False, True, True], id="success-mid-window"),
            pytest.param([True, True, False, True, True], id="window-slid-past-break"),
        ],
    )
    def test_window_containing_a_success_is_not_an_oscillation(self, outcomes):
        middleware = HarnessGuardMiddleware(HarnessGuardConfig(detect_alternating_loops=True))
        results = []
        for index, failed in enumerate(outcomes):
            name = ("web_fetch", "bash")[index % 2]
            content = f"Error: attempt {index} failed" if failed else '{"ok": true}'
            results.append(
                middleware.wrap_tool_call(
                    _make_request(name, {}, tool_call_id=f"call-{index}", thread_id="t-osc-break", run_id="r-osc-break"),
                    lambda r, name=name, content=content, failed=failed: ToolMessage(content=content, tool_call_id=r.tool_call["id"], name=name, status="error" if failed else "success"),
                )
            )

        assert all("OSCILLATION DETECTED" not in str(result.content) for result in results)
        assert not any((result.additional_kwargs.get(HARNESS_GUARD_KEY) or {}).get("oscillation_warning") for result in results)

    @pytest.mark.asyncio
    async def test_async_awrap_tool_call(self):
        middleware = HarnessGuardMiddleware(HarnessGuardConfig())
        req = _make_request("bash", {"command": "run_bad.sh"})

        async def async_handler(r):
            return ToolMessage(
                content="bash: run_bad.sh: command not found",
                tool_call_id=r.tool_call["id"],
                name="bash",
                status="error",
            )

        res = await middleware.awrap_tool_call(req, async_handler)
        assert "[HARNESS GUARD]" in res.content
        assert "Command 'run_bad.sh' was not found" in res.content

    def test_command_result_processing(self):
        from langgraph.types import Command

        middleware = HarnessGuardMiddleware(HarnessGuardConfig())
        req = _make_request("subagent_task", {"subtask": "fetch data"}, tool_call_id="call-sub")

        inner_msg = ToolMessage(
            content="ModuleNotFoundError: No module named 'polars'",
            tool_call_id="call-sub",
            name="subagent_task",
            status="error",
        )
        cmd = Command(update={"messages": [inner_msg]})

        res = middleware.wrap_tool_call(req, lambda r: cmd)
        assert isinstance(res, Command)
        assert "[HARNESS GUARD]" in inner_msg.content
        assert "polars" in inner_msg.content

    def test_huge_output_error_classification(self):
        middleware = HarnessGuardMiddleware(HarnessGuardConfig())
        req = _make_request("bash", {"command": "big_log.sh"})

        huge_content = "Normal log line\n" * 5000 + "ModuleNotFoundError: No module named 'torch_geometric'"
        res = middleware.wrap_tool_call(
            req,
            lambda r: ToolMessage(content=huge_content, tool_call_id=r.tool_call["id"], name="bash", status="error"),
        )
        assert "[HARNESS GUARD]" in res.content
        assert "torch_geometric" in res.content


def _alternating_loop_graph(final_query_succeeds: bool):
    """A real create_agent graph whose tools fail, alternate, then maybe recover."""
    from _agent_e2e_helpers import FakeToolCallingModel
    from langchain.agents import create_agent
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool

    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

    query_results = iter(["Error: database is locked", '{"rows": 3, "ok": true}' if final_query_succeeds else "Error: database is locked"])

    @tool
    def fetch_page(url: str) -> str:
        """Fetch a page."""
        return "Error: upstream returned 503"

    @tool
    def query_rows(sql: str) -> str:
        """Query rows."""
        return next(query_results)

    calls = [("fetch_page", {"url": "https://example.com"}), ("query_rows", {"sql": "select 1"})] * 2
    responses = [AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call-{index}", "type": "tool_call"}]) for index, (name, args) in enumerate(calls)]
    responses.append(AIMessage(content="done"))
    return create_agent(
        model=FakeToolCallingModel(responses=responses),
        tools=[fetch_page, query_rows],
        middleware=[HarnessGuardMiddleware(HarnessGuardConfig()), ToolErrorHandlingMiddleware()],
    )


def _last_tool_message(state):
    return [message for message in state["messages"] if isinstance(message, ToolMessage)][-1]


def _check_guarded_edit(batch_file, suffix, source, args, expected, *, blocking=True):
    from _agent_e2e_helpers import build_single_tool_call_model

    target, reads, writes, state = batch_file
    target = target.with_suffix(suffix)
    target.write_bytes(source)
    path = f"{WORKSPACE}/{target.name}"
    model = build_single_tool_call_model(tool_name="str_replace", tool_args={"path": path, **args})
    guard = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=blocking))
    result = edit_agent(model, guard).invoke(state, context={"thread_id": "guard-test"})
    message = _last_tool_message(result)
    # Every accepted example changes the file, including the single edit to empty JSON.
    if expected == source:
        assert message.status == "error"
        assert message.additional_kwargs[HARNESS_GUARD_KEY]["reason"] == "syntax_error"
        writes.assert_not_called()
    else:
        assert message.content == "OK"
        writes.assert_called_once()
    assert target.read_bytes() == expected
    assert reads.call_count == 1


@pytest.mark.parametrize(
    ("source", "closing_replacement", "blocking", "expected"),
    [
        (b"value = (1)\n", "]", True, b"value = [1]\n"),
        (b"value = (1)\n", "}", True, b"value = (1)\n"),
        (b"value = (1)\n", "}", False, b"value = [1}\n"),
        (b"value := (1)\n", "}", True, b"value := [1}\n"),
    ],
)
def test_batch_syntax_guard_checks_only_the_complete_edit(batch_file, monkeypatch, source, closing_replacement, blocking, expected):
    from deerflow.agents.middlewares import harness_guard_middleware as guard

    syntax = MagicMock(wraps=guard.verify_content_syntax)
    monkeypatch.setattr(guard, "verify_content_syntax", syntax)
    edits = [{"old_str": "(", "new_str": "["}, {"old_str": ")", "new_str": closing_replacement}]
    _check_guarded_edit(batch_file, ".py", source, {"edits": edits}, expected, blocking=blocking)
    checks = [source.decode()] if blocking else []
    if blocking and source == b"value = (1)\n":
        checks.append(f"value = [1{closing_replacement}\n")
    assert [call.args for call in syntax.call_args_list] == [(f"{WORKSPACE}/test.py", text) for text in checks]


@pytest.mark.parametrize(
    ("suffix", "source", "old", "new", "expected"),
    [
        (".py", b"value = 1\r\n", "1", "2", b"value = 2\r\n"),
        (".py", b"value = 1\r\n", "1", "(", b"value = 1\r\n"),
        (".py", b"value = (\nother = (\n", "value = (", "value = 1", b"value = 1\nother = (\n"),
        (".json", b'{"value": 1}\r\n', "1", "2", b'{"value": 2}\r\n'),
        (".json", b'{"value": 1}\n', "1", "[", b'{"value": 1}\n'),
    ],
    ids=["python-valid", "python-invalid", "python-partial-repair", "json-valid", "json-invalid"],
)
def test_single_syntax_guard_checks_the_written_candidate(batch_file, suffix, source, old, new, expected):
    _check_guarded_edit(batch_file, suffix, source, {"old_str": old, "new_str": new}, expected)


@pytest.mark.parametrize("edit", ["repair-source", "executable-candidate", "candidate-at-parser-limit"])
def test_single_edit_handles_python_parser_depth(batch_file, edit):
    from _agent_e2e_helpers import build_single_tool_call_model

    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

    target, reads, writes, state = batch_file
    target = target.with_suffix(".py")
    path = f"{WORKSPACE}/{target.name}"
    simple = "value = 1"
    term_count = 2_980 if edit == "executable-candidate" else 10_000
    deep = "value = " + " + ".join(["1"] * term_count)
    source, candidate = (deep, simple) if edit == "repair-source" else (simple, deep)
    candidate_bytes = f"{candidate}\r\n".encode()
    if edit == "executable-candidate":
        # A fresh interpreter keeps pytest's stack depth out of the executability check.
        result = subprocess.run(
            [sys.executable, "-I", "-c", "import sys\nexec(sys.stdin.buffer.read())\nprint(value)"],
            input=candidate_bytes,
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert result.stdout.strip() == str(term_count).encode()
    else:
        with pytest.raises(RecursionError):
            ast.parse(deep)
    target.write_bytes(f"{source}\r\n".encode())

    gate = ReadBeforeWriteMiddleware()
    guard = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
    context = {"thread_id": "guard-test"}
    reader = build_single_tool_call_model(tool_name="read_file", tool_args={"path": path})
    read_state = edit_agent(reader, gate, guard).invoke(state, context=context)
    reads.reset_mock()

    editor = build_single_tool_call_model(tool_name="str_replace", tool_args={"path": path, "old_str": source, "new_str": candidate})
    result = edit_agent(editor, gate, guard).invoke(read_state, context=context)

    assert _last_tool_message(result).content == "OK"
    assert target.read_bytes() == candidate_bytes
    reads.assert_called_once()
    writes.assert_called_once()


@pytest.mark.parametrize("edit_mode", ["empty-batch", "valid-batch", "empty-single"])
def test_str_replace_syntax_guard_checks_empty_json_only_for_batches(batch_file, edit_mode):
    first, second = '{\r\n  "first": 1,\r\n', '  "second": 2\r\n}\r\n'
    source = first + second
    if edit_mode == "empty-single":
        args = {"old_str": source, "new_str": "", "replace_all": True}
        expected = b""
    elif edit_mode == "empty-batch":
        args = {"edits": [{"old_str": first, "new_str": ""}, {"old_str": second, "new_str": ""}]}
        expected = source.encode()
    else:
        args = {"edits": [{"old_str": '"first": 1', "new_str": '"first": 3'}, {"old_str": '"second": 2', "new_str": '"second": 4'}]}
        expected = b'{\r\n  "first": 3,\r\n  "second": 4\r\n}\r\n'
    _check_guarded_edit(batch_file, ".json", source.encode(), args, expected)


class TestAlternatingLoopGraph:
    @pytest.mark.asyncio
    async def test_recovery_result_reaches_state_unchanged(self):
        graph = _alternating_loop_graph(final_query_succeeds=True)
        state = await graph.ainvoke({"messages": [("user", "count the rows")]}, context={"thread_id": "t-graph", "run_id": "r-graph"})

        recovered = _last_tool_message(state)
        assert recovered.name == "query_rows"
        assert recovered.additional_kwargs[TOOL_META_KEY]["status"] == "success"
        assert recovered.content == '{"rows": 3, "ok": true}'
        assert json.loads(recovered.content) == {"rows": 3, "ok": True}
        assert HARNESS_GUARD_KEY not in recovered.additional_kwargs

    @pytest.mark.asyncio
    async def test_failing_alternation_still_warns(self):
        graph = _alternating_loop_graph(final_query_succeeds=False)
        state = await graph.ainvoke({"messages": [("user", "count the rows")]}, context={"thread_id": "t-graph-fail", "run_id": "r-graph-fail"})

        failed = _last_tool_message(state)
        assert failed.additional_kwargs[TOOL_META_KEY]["status"] == "error"
        assert "OSCILLATION DETECTED" in failed.content
        assert failed.additional_kwargs[HARNESS_GUARD_KEY]["oscillation_warning"] is True
