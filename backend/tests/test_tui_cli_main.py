"""Integration tests for ``main`` dispatch (headless paths), with a fake session."""

import errno
import io
import json
import os
from contextlib import suppress
from io import StringIO
from types import SimpleNamespace

import pytest

from deerflow.client import StreamEvent
from deerflow.tui import cli


class _FakeClient:
    def __init__(self):
        self.stream_kwargs = None

    def stream(self, message, *, thread_id=None, **kwargs):
        self.stream_kwargs = kwargs
        yield StreamEvent(type="messages-tuple", data={"type": "ai", "content": "hi", "id": "m1"})
        yield StreamEvent(type="end", data={"usage": {"total_tokens": 1}})


class _FakeSession:
    latest = None

    def __init__(self):
        self.client = _FakeClient()
        type(self).latest = self

    def resolve_thread(self, plan):
        return None


def test_main_print_outputs_final_ai_answer(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", _FakeSession)
    rc = cli.main(["--print", "hello"])
    assert rc == 0
    assert capsys.readouterr().out == "hi\n"


@pytest.mark.parametrize("mode", ["--print", "--json", "--cli"])
def test_piped_message_preserves_indentation_and_trims_trailing_whitespace(monkeypatch, tmp_path, mode):
    from _agent_e2e_helpers import FakeToolCallingModel
    from _replay_fixture import prepare_hermetic_extras
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from deerflow.agents.middlewares.input_sanitization_middleware import frame_untrusted_text
    from deerflow.config import app_config

    prompts = []

    class RecordingModel(FakeToolCallingModel):
        def _generate(self, messages, *args, **kwargs):
            prompts.append(messages[-1].content)
            return super()._generate(messages, *args, **kwargs)

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(prepare_hermetic_extras(tmp_path)))
    config = app_config.AppConfig(
        models=[{"name": "offline", "model": "offline", "use": "langchain_openai:ChatOpenAI"}],
        sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        skills={"path": str(tmp_path / "skills")},
        memory={"enabled": False, "injection_enabled": False},
        database={"backend": "memory"},
    )
    # The skills loader also reads the config from a background thread.
    monkeypatch.setattr(app_config, "_app_config", config)
    monkeypatch.setattr(app_config, "_app_config_is_custom", True)
    monkeypatch.setattr("deerflow.runtime.checkpointer.provider.get_checkpointer", InMemorySaver)
    monkeypatch.setattr("deerflow.client.create_chat_model", lambda **kwargs: RecordingModel(responses=[AIMessage(content="ok")]))
    monkeypatch.setattr(cli.sys, "stdin", StringIO("  - apple\n  - banana\n\n   \n"))
    assert cli.main([mode]) == 0
    assert prompts == [frame_untrusted_text("  - apple\n  - banana")]


@pytest.mark.parametrize("mode", ["--print", "--json", "--cli"])
def test_whitespace_only_piped_message_is_rejected(monkeypatch, capsys, mode):
    monkeypatch.setattr(cli.sys, "stdin", StringIO(" \t\n"))
    assert cli.main([mode]) == 2
    assert "No message provided." in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["--print", "--json"])
def test_undecodable_piped_message_reports_a_headless_error(monkeypatch, capsys, mode):
    monkeypatch.setattr(cli.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\xff"), encoding="utf-8"))
    monkeypatch.setattr(cli, "_make_session", lambda: pytest.fail("invalid input should not start a session"))
    assert cli.main([mode]) == 1
    captured = capsys.readouterr()
    assert "utf-8" in captured.err and "Traceback" not in captured.err
    if mode == "--json":
        assert json.loads(captured.out) == {"type": "error", "data": {"message": captured.err.removeprefix("Error: ").strip()}}
    else:
        assert captured.out == ""


def test_main_print_passes_explicit_recursion_limit(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", _FakeSession)
    rc = cli.main(["--recursion-limit", "250", "--print", "hello"])
    assert rc == 0
    assert _FakeSession.latest.client.stream_kwargs == {"recursion_limit": 250}


def test_main_print_omits_default_recursion_limit(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", _FakeSession)
    rc = cli.main(["--print", "hello"])
    assert rc == 0
    assert _FakeSession.latest.client.stream_kwargs == {}


def test_main_json_emits_ndjson_stream_events(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", _FakeSession)
    rc = cli.main(["--json", "hello"])
    assert rc == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    payloads = [json.loads(ln) for ln in lines]
    assert payloads[0]["type"] == "messages-tuple"
    assert payloads[-1]["type"] == "end"


def test_main_json_passes_explicit_recursion_limit(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", _FakeSession)
    rc = cli.main(["--recursion-limit", "250", "--json", "hello"])
    assert rc == 0
    assert _FakeSession.latest.client.stream_kwargs == {"recursion_limit": 250}


def test_invalid_recursion_limit_fails_before_session_creation(monkeypatch):
    def fail_if_called():
        raise AssertionError("session should not be created for invalid CLI input")

    monkeypatch.setattr(cli, "_make_session", fail_if_called)
    with pytest.raises(SystemExit):
        cli.main(["--recursion-limit", "0", "--print", "hello"])


def test_main_headless_help_returns_2_and_prints_usage(monkeypatch, capsys):
    # On a TTY with no message and no piped stdin, --cli has nothing to run.
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    rc = cli.main(["--cli"])
    assert rc == 2
    assert "deerflow" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# Headless error boundary: client/setup failures must not escape main() as
# tracebacks. --print reports on stderr; --json appends one terminal error
# record while keeping every stdout line valid NDJSON. KeyboardInterrupt and
# SystemExit are not part of the boundary.
# --------------------------------------------------------------------------- #


def _raising_session(exc, *, stream_events_before_failure=0):
    def fail(*args, **kwargs):
        raise exc

    def stream(message, *, thread_id=None, **kwargs):
        for _ in range(stream_events_before_failure):
            yield StreamEvent(type="messages-tuple", data={"type": "ai", "content": "hi", "id": "m1"})
        raise exc

    return SimpleNamespace(resolve_thread=lambda plan: "thread-1", client=SimpleNamespace(stream=stream))


def test_main_print_client_failure_reports_error_without_traceback(monkeypatch, capsys):
    session = _raising_session(RuntimeError("Thread requires delta mode"))
    monkeypatch.setattr(cli, "_make_session", lambda: session)
    rc = cli.main(["--print", "hello"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Thread requires delta mode" in captured.err
    assert captured.out == ""
    assert "Traceback" not in captured.err


def test_main_json_failure_before_first_event_emits_single_error_record(monkeypatch, capsys):
    session = _raising_session(RuntimeError("Thread requires delta mode"))
    monkeypatch.setattr(cli, "_make_session", lambda: session)
    rc = cli.main(["--json", "hello"])
    captured = capsys.readouterr()
    assert rc == 1
    payloads = [json.loads(ln) for ln in captured.out.splitlines() if ln.strip()]
    assert payloads == [{"type": "error", "data": {"message": "Thread requires delta mode"}}]
    assert "Thread requires delta mode" in captured.err


def test_main_json_failure_after_event_keeps_every_line_valid_json(monkeypatch, capsys):
    session = _raising_session(RuntimeError("checkpoint mode mismatch"), stream_events_before_failure=1)
    monkeypatch.setattr(cli, "_make_session", lambda: session)
    rc = cli.main(["--json", "hello"])
    captured = capsys.readouterr()
    assert rc == 1
    payloads = [json.loads(ln) for ln in captured.out.splitlines() if ln.strip()]
    assert payloads[0]["type"] == "messages-tuple"
    assert payloads[-1] == {"type": "error", "data": {"message": "checkpoint mode mismatch"}}


def test_main_session_creation_failure_reports_error_without_traceback(monkeypatch, capsys):
    def fail():
        raise RuntimeError("no checkpointer configured")

    monkeypatch.setattr(cli, "_make_session", fail)
    rc = cli.main(["--print", "hello"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "no checkpointer configured" in captured.err
    assert "Traceback" not in captured.err


def test_main_thread_resolution_failure_emits_json_error_record(monkeypatch, capsys):
    def fail():
        raise RuntimeError("thread lookup failed")

    session = SimpleNamespace(resolve_thread=lambda plan: fail(), client=SimpleNamespace())
    monkeypatch.setattr(cli, "_make_session", lambda: session)
    rc = cli.main(["--json", "hello"])
    captured = capsys.readouterr()
    assert rc == 1
    payloads = [json.loads(ln) for ln in captured.out.splitlines() if ln.strip()]
    assert payloads[-1]["type"] == "error"


def test_main_headless_boundary_preserves_keyboard_interrupt(monkeypatch):
    session = _raising_session(KeyboardInterrupt())
    monkeypatch.setattr(cli, "_make_session", lambda: session)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["--print", "hello"])


class _BrokenStdout:
    """A stdout whose consumer closed the pipe early (e.g. ``| head``)."""

    def isatty(self):
        return False

    def write(self, *_args, **_kwargs):
        raise BrokenPipeError

    def flush(self):
        pass

    def fileno(self):
        raise OSError  # forces the devnull dup2 to take its best-effort path


def test_main_print_broken_pipe_exits_without_traceback(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", _FakeSession)
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    stdout = os.fdopen(write_fd, "w", encoding="utf-8")
    try:
        monkeypatch.setattr(cli.sys, "stdout", stdout)
        rc = cli.main(["--print", "hello"])
        assert rc == 1
        stdout.flush()  # Repeat the flush Python performs at shutdown.
    finally:
        # A close-time flush must not mask a failed assertion above.
        with suppress(BrokenPipeError):
            stdout.close()
    assert capsys.readouterr().err == ""


def test_main_json_broken_pipe_error_record_fails_silently(monkeypatch):
    session = _raising_session(RuntimeError("boom"))
    monkeypatch.setattr(cli, "_make_session", lambda: session)
    monkeypatch.setattr(cli.sys, "stdout", _BrokenStdout())
    rc = cli.main(["--json", "hello"])
    assert rc == 1


class _EinvalStdout(_BrokenStdout):
    """Windows can report a closed pipe as EINVAL."""

    def write(self, *_args, **_kwargs):
        raise OSError(errno.EINVAL, "Invalid argument")


def test_main_print_einval_is_a_closed_pipe_on_windows(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_IS_WINDOWS", True)
    monkeypatch.setattr(cli, "_make_session", _FakeSession)
    monkeypatch.setattr(cli.sys, "stdout", _EinvalStdout())

    assert cli.main(["--print", "hello"]) == 1
    assert capsys.readouterr().err == ""


def test_main_print_einval_still_raises_elsewhere(monkeypatch):
    monkeypatch.setattr(cli, "_IS_WINDOWS", False)
    monkeypatch.setattr(cli, "_make_session", _FakeSession)
    monkeypatch.setattr(cli.sys, "stdout", _EinvalStdout())

    with pytest.raises(OSError, match="Invalid argument"):
        cli.main(["--print", "hello"])


# --------------------------------------------------------------------------- #
# Headless exit status: an LLM error fallback is a failed run, not an answer.
# --------------------------------------------------------------------------- #


def _ai(msg_id, content, **additional_kwargs):
    data = {"type": "ai", "content": content, "id": msg_id}
    if additional_kwargs:
        data["additional_kwargs"] = additional_kwargs
    return StreamEvent(type="messages-tuple", data=data)


def _tool(name, content, msg_id="tool-1"):
    data = {"type": "tool", "content": content, "name": name, "tool_call_id": "call-1", "id": msg_id}
    return StreamEvent(type="messages-tuple", data=data)


class _ScriptedClient:
    def __init__(self, events):
        self._events = events

    def stream(self, message, *, thread_id=None, **kwargs):
        yield from self._events


class _ScriptedSession:
    def __init__(self, events):
        self.client = _ScriptedClient(events)

    def resolve_thread(self, plan):
        return "thread-1"


def _fallback_events():
    return [
        _ai("m1", "Let me look."),
        _ai(
            "m2",
            "The configured LLM provider rejected the request because authentication or access is invalid.",
            deerflow_error_fallback=True,
            error_type="AuthenticationError",
            error_reason="auth",
        ),
    ]


@pytest.fixture
def run_headless(monkeypatch):
    def _run(argv, events):
        monkeypatch.setattr(cli, "_make_session", lambda: _ScriptedSession(events))
        return cli.main(argv)

    return _run


@pytest.mark.parametrize("mode", ["--print", "--json"])
def test_headless_exits_nonzero_when_final_message_is_error_fallback(mode, run_headless, capsys):
    assert run_headless([mode, "hello"], _fallback_events()) == 1
    assert capsys.readouterr().err == "Error: LLM request failed (error_type=AuthenticationError, error_reason=auth)\n"


def test_json_appends_error_record_after_error_fallback(run_headless, capsys):
    assert run_headless(["--json", "hello"], _fallback_events()) == 1
    payloads = [json.loads(ln) for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert [p["type"] for p in payloads] == ["messages-tuple", "messages-tuple", "error"]
    assert payloads[-1]["data"] == {"message": "LLM request failed (error_type=AuthenticationError, error_reason=auth)"}


def test_print_still_writes_fallback_text_to_stdout(run_headless, capsys):
    run_headless(["--print", "hello"], _fallback_events())
    assert "authentication or access is invalid" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["--print", "--json"])
def test_headless_detects_fallback_flag_sent_as_metadata_only_followup(mode, run_headless):
    events = [_ai("m1", "partial answer"), _ai("m1", "", deerflow_error_fallback=True, error_reason="Model returned an empty terminal response")]
    assert run_headless([mode, "hello"], events) == 1


@pytest.mark.parametrize("mode", ["--print", "--json"])
def test_headless_exits_zero_on_normal_answer(mode, run_headless, capsys):
    assert run_headless([mode, "hello"], [_ai("m1", "4")]) == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("mode", ["--print", "--json"])
def test_headless_output_survives_a_stdout_that_is_not_utf8(mode, run_headless, monkeypatch):
    # Redirected or piped, stdout on Windows uses the ANSI code page, not UTF-8.
    raw = io.BytesIO()
    monkeypatch.setattr(cli.sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252", newline="\n"))
    assert run_headless([mode, "hello"], [_ai("m1", "✅ 完成")]) == 0
    cli.sys.stdout.flush()
    out = raw.getvalue().decode("cp1252")
    if mode == "--json":
        assert json.loads(out.splitlines()[0])["data"]["content"] == "✅ 完成"
    else:
        assert out == "? ??\n"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_json_output_keeps_non_ascii_raw_on_a_utf8_stdout(encoding, run_headless, monkeypatch):
    # json.loads reads escaped and raw text alike, so check the bytes: UTF-8 output is not escaped.
    raw = io.BytesIO()
    monkeypatch.setattr(cli.sys, "stdout", io.TextIOWrapper(raw, encoding=encoding, newline="\n"))
    assert run_headless(["--json", "hello"], [_ai("m1", "✅ 完成")]) == 0
    cli.sys.stdout.flush()
    assert "✅ 完成" in raw.getvalue().decode(encoding).splitlines()[0]


def test_print_outputs_only_last_ai_message(run_headless, capsys):
    assert run_headless(["--print", "hello"], [_ai("m1", "draft"), _ai("m2", "fi"), _ai("m2", "nal")]) == 0
    assert capsys.readouterr().out == "final\n"


def test_print_outputs_clarification_question_instead_of_an_empty_line(run_headless, capsys):
    events = [_ai("m1", ""), _ai("m2", ""), _tool("ask_clarification", "❓ Which city?")]
    assert run_headless(["--print", "Plan a trip."], events) == 0
    assert capsys.readouterr().out == "❓ Which city?\n"


def test_print_clarification_question_supersedes_earlier_ai_text(run_headless, capsys):
    events = [_ai("m1", "Let me check."), _tool("ask_clarification", "❓ Which city?")]
    assert run_headless(["--print", "Plan a trip."], events) == 0
    assert capsys.readouterr().out == "❓ Which city?\n"


def test_print_joins_multiple_clarification_questions_in_order(run_headless, capsys):
    events = [
        _ai("m1", ""),
        _tool("ask_clarification", "❓ Which city?", msg_id="tool-1"),
        _tool("ask_clarification", "❓ Which month?", msg_id="tool-2"),
    ]
    assert run_headless(["--print", "Plan a trip."], events) == 0
    assert capsys.readouterr().out == "❓ Which city?\n❓ Which month?\n"


def test_print_deduplicates_repeated_clarification_message_ids(run_headless, capsys):
    events = [
        _tool("ask_clarification", "❓ Which city?", msg_id="tool-1"),
        _tool("ask_clarification", "❓ Which city?", msg_id="tool-1"),
        _tool("ask_clarification", "❓ Which month?", msg_id="tool-2"),
        _tool("ask_clarification", "❓ Which city?", msg_id="tool-1"),
    ]
    assert run_headless(["--print", "Plan a trip."], events) == 0
    assert capsys.readouterr().out == "❓ Which city?\n❓ Which month?\n"


def test_print_ignores_other_tool_results(run_headless, capsys):
    assert run_headless(["--print", "hello"], [_tool("bash", "command output")]) == 0
    assert capsys.readouterr().out == "\n"


def test_json_still_emits_the_clarification_tool_event(run_headless, capsys):
    events = [_ai("m1", ""), _tool("ask_clarification", "❓ Which city?")]
    assert run_headless(["--json", "Plan a trip."], events) == 0
    payloads = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert payloads[-1]["data"]["name"] == "ask_clarification"
    assert payloads[-1]["data"]["content"] == "❓ Which city?"


@pytest.mark.parametrize("mode", ["--print", "--json"])
def test_headless_recovered_run_is_not_a_failure(mode, run_headless):
    # A fallback earlier in the thread does not fail a run whose final answer succeeded.
    events = [_ai("m1", "oops", deerflow_error_fallback=True, error_reason="auth"), _ai("m2", "real answer")]
    assert run_headless([mode, "hello"], events) == 0


# --------------------------------------------------------------------------- #
# Thread discovery: `deerflow threads list` reuses the embedded client's
# paginated thread listing, so a script can find an id for --resume.
# --------------------------------------------------------------------------- #

_THREADS = {
    "thread_list": [
        {"thread_id": "thread-aaaa", "updated_at": "2026-11-30T09:00:00Z", "title": "Bug triage"},
        {"thread_id": "thread-bbbb", "updated_at": "2026-11-29T18:30:00Z", "title": None},
    ]
}


class _ThreadListingSession:
    latest = None

    def __init__(self, document=None, error=None):
        self.document = document
        self.error = error
        self.calls = []
        type(self).latest = self

    def list_threads(self, limit=20, *, sort_by="updated_at"):
        self.calls.append((limit, sort_by))
        if self.error is not None:
            raise self.error
        return self.document


def test_main_threads_list_prints_ids_titles_and_update_times(monkeypatch, capsys):
    session = _ThreadListingSession(_THREADS)
    monkeypatch.setattr(cli, "_make_session", lambda: session)

    rc = cli.main(["threads", "list"])

    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["THREAD", "ID", "UPDATED", "TITLE"]
    assert "thread-aaaa" in lines[1]
    assert "2026-11-30T09:00:00Z" in lines[1]
    assert "Bug triage" in lines[1]
    assert "thread-bbbb" in lines[2]
    assert "(untitled)" in lines[2]
    assert session.calls == [(20, "updated_at")]


@pytest.mark.parametrize(("encoding", "expected"), [("gbk", "进展 ?"), ("utf-8", "进展 📊")])
def test_main_threads_list_replaces_only_unencodable_title_characters(monkeypatch, encoding, expected):
    document = {"thread_list": [{"thread_id": "work", "title": "进展 📊"}]}
    monkeypatch.setattr(cli, "_make_session", lambda: _ThreadListingSession(document))
    raw = io.BytesIO()
    monkeypatch.setattr(cli.sys, "stdout", io.TextIOWrapper(raw, encoding=encoding, newline="\n"))
    assert cli.main(["threads", "list"]) == 0
    assert raw.getvalue().decode(encoding).splitlines()[1].endswith(expected)


def test_main_help_advertises_thread_listing(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])

    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "deerflow threads list" in help_text
    assert "--resume=THREAD" in help_text


def test_main_threads_list_json_emits_one_thread_list_document(monkeypatch, capsys):
    session = _ThreadListingSession(_THREADS)
    monkeypatch.setattr(cli, "_make_session", lambda: session)

    rc = cli.main(["threads", "list", "--json"])

    assert rc == 0
    assert json.loads(capsys.readouterr().out) == _THREADS
    assert session.calls == [(20, "updated_at")]


def test_main_threads_list_passes_the_limit(monkeypatch, capsys):
    session = _ThreadListingSession(_THREADS)
    monkeypatch.setattr(cli, "_make_session", lambda: session)

    assert cli.main(["threads", "list", "--limit", "5"]) == 0

    assert session.calls == [(5, "updated_at")]
    assert "thread-aaaa" in capsys.readouterr().out


def test_main_threads_list_reports_an_empty_list(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", lambda: _ThreadListingSession({"thread_list": []}))

    assert cli.main(["threads", "list"]) == 0

    assert capsys.readouterr().out.strip() == "No threads found."


def test_main_threads_list_reports_client_failure_without_traceback(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", lambda: _ThreadListingSession(error=RuntimeError("checkpointer unavailable")))

    rc = cli.main(["threads", "list"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "checkpointer unavailable" in captured.err
    assert "Traceback" not in captured.err


def test_main_threads_list_rejects_a_non_positive_limit(monkeypatch):
    def fail_if_called():
        raise AssertionError("session should not be created for invalid input")

    monkeypatch.setattr(cli, "_make_session", fail_if_called)
    with pytest.raises(SystemExit):
        cli.main(["threads", "list", "--limit", "0"])


def test_main_chat_subcommand_keeps_threads_words_as_a_message(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_make_session", _FakeSession)

    assert cli.main(["chat", "--print", "threads list"]) == 0

    assert capsys.readouterr().out == "hi\n"


def test_main_threads_list_reads_a_real_session_and_checkpointer(monkeypatch, capsys):
    from _thread_checkpoint_helpers import make_saver, put_thread

    from deerflow.client import DeerFlowClient
    from deerflow.tui.session import Session

    with make_saver("sqlite") as saver:
        put_thread(saver, "thread-created-first", ["2023-01-01T10:00:00Z"], title="First")
        put_thread(saver, "thread-created-second", ["2023-01-02T10:00:00Z"], title="Second")
        # The first-created thread is the most recently written one.
        put_thread(saver, "thread-created-first", ["2023-01-03T10:00:00Z"], title="First")
        # list_threads only needs the checkpointer; __init__ would load config.
        client = DeerFlowClient.__new__(DeerFlowClient)
        client._checkpointer = saver
        monkeypatch.setattr(cli, "_make_session", lambda: Session(client=client))

        assert cli.main(["threads", "list", "--limit", "1"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert "thread-created-first" in lines[1]
    assert "First #0" in lines[1]
    assert "thread-created-second" not in lines[1]


@pytest.mark.parametrize(
    ("ref", "interrupted_reads", "expected_thread"),
    [
        pytest.param("planning", ["planning"], "planning", id="exact-id-in-fallback"),
        pytest.param("Notes", ["Notes"], None, id="unverified-id"),
        pytest.param("Notes", [], "weekly-notes", id="verified-id-miss"),
        pytest.param("Notes", ["shadow"], "weekly-notes", id="recent-title-after-scan-error"),
        pytest.param("Roadmap", ["shadow"], None, id="old-title-after-scan-error"),
        pytest.param("Notes", ["shadow", "shadow"], None, id="fallback-read-also-fails"),
        pytest.param("fresh-id", [], "fresh-id", id="new-id-after-complete-scan"),
    ],
)
def test_main_resume_handles_checkpoint_read_errors(monkeypatch, capsys, ref, interrupted_reads, expected_thread):
    from sqlite3 import OperationalError

    from _thread_checkpoint_helpers import make_saver
    from langgraph.checkpoint.base import empty_checkpoint

    from deerflow.client import DeerFlowClient
    from deerflow.tui.session import Session

    streamed_threads = []

    def stream(_message, *, thread_id):
        streamed_threads.append(thread_id)
        yield _ai("m1", "Continued")

    with make_saver("sqlite") as saver:
        threads = [("t-old", "Roadmap")]
        threads.extend((f"filler-{i}", "Filler") for i in range(100))
        # Both the full scan and its recent-thread fallback read "shadow" first.
        threads.extend([("planning", "Planner"), ("weekly-notes", "Notes"), ("shadow", "planning")])
        for thread_id, title in threads:
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = {"title": title}
            checkpoint["channel_versions"] = {"title": 1}
            saver.put({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}, checkpoint, {"source": "input", "step": -1, "parents": {}}, {"title": 1})
        original_get = saver.get_tuple
        pending_interrupts = list(interrupted_reads)

        def get_tuple(config):
            if pending_interrupts and config["configurable"]["thread_id"] == pending_interrupts[0]:
                pending_interrupts.pop(0)
                raise OperationalError("Checkpoint read interrupted")
            return original_get(config)

        monkeypatch.setattr(saver, "get_tuple", get_tuple)
        client = DeerFlowClient.__new__(DeerFlowClient)
        client._checkpointer = saver
        monkeypatch.setattr(client, "stream", stream)
        monkeypatch.setattr(cli, "_make_session", lambda: Session(client=client))

        status = cli.main([f"--resume={ref}", "--print", "Continue"])

    assert not pending_interrupts
    captured = capsys.readouterr()
    if expected_thread is None:
        assert status == 1
        assert streamed_threads == []
        assert captured.out == ""
        lookup = "ID" if ref in interrupted_reads else "title"
        assert f"Could not verify saved thread {lookup} {ref!r}. Please retry." in captured.err
    else:
        assert status == 0
        assert streamed_threads == [expected_thread]
        assert captured.out == "Continued\n"


class _BrokenFlushStdout:
    def write(self, *_args, **_kwargs):
        return 0

    def flush(self):
        raise BrokenPipeError

    def fileno(self):
        raise OSError


def test_main_threads_list_flushes_inside_the_broken_pipe_boundary(monkeypatch):
    monkeypatch.setattr(cli, "_make_session", lambda: _ThreadListingSession(_THREADS))
    monkeypatch.setattr(cli.sys, "stdout", _BrokenFlushStdout())

    assert cli.main(["threads", "list"]) == 1


def test_main_threads_list_sizes_columns_to_include_headings(monkeypatch, capsys):
    document = {"thread_list": [{"thread_id": "work", "updated_at": "2026-11-30T09:00:00Z", "title": "Short title"}]}
    monkeypatch.setattr(cli, "_make_session", lambda: _ThreadListingSession(document))

    assert cli.main(["threads", "list"]) == 0

    header, row = capsys.readouterr().out.splitlines()
    assert header.index("UPDATED") == row.index("2026-11-30T09:00:00Z")
    assert header.index("TITLE") == row.index("Short title")
