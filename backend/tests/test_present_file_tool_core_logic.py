"""Core behavior tests for present_files path normalization."""

import importlib
from types import SimpleNamespace

import pytest

from deerflow.config.paths import Paths

present_file_tool_module = importlib.import_module("deerflow.tools.builtins.present_file_tool")


def _make_runtime(outputs_path: str) -> SimpleNamespace:
    return SimpleNamespace(
        state={"thread_data": {"outputs_path": outputs_path}},
        context={"thread_id": "thread-1"},
        config={},
    )


def test_present_files_normalizes_host_outputs_path(tmp_path):
    outputs_dir = tmp_path / "threads" / "thread-1" / "user-data" / "outputs"
    outputs_dir.mkdir(parents=True)
    artifact_path = outputs_dir / "report.md"
    artifact_path.write_text("ok")

    result = present_file_tool_module.present_file_tool.func(
        runtime=_make_runtime(str(outputs_dir)),
        filepaths=[str(artifact_path)],
        tool_call_id="tc-1",
    )

    assert result.update["artifacts"] == ["/mnt/user-data/outputs/report.md"]
    assert result.update["messages"][0].content == "Successfully presented files"


def test_present_files_keeps_virtual_outputs_path(tmp_path, monkeypatch):
    outputs_dir = tmp_path / "threads" / "thread-1" / "user-data" / "outputs"
    outputs_dir.mkdir(parents=True)
    artifact_path = outputs_dir / "summary.json"
    artifact_path.write_text("{}")

    monkeypatch.setattr(
        present_file_tool_module,
        "get_paths",
        lambda: SimpleNamespace(resolve_virtual_path=lambda thread_id, path, *, user_id=None: artifact_path),
    )

    result = present_file_tool_module.present_file_tool.func(
        runtime=_make_runtime(str(outputs_dir)),
        filepaths=["/mnt/user-data/outputs/summary.json"],
        tool_call_id="tc-2",
    )

    assert result.update["artifacts"] == ["/mnt/user-data/outputs/summary.json"]


@pytest.mark.no_auto_user
def test_present_files_uses_runtime_user_for_virtual_outputs_path(tmp_path, monkeypatch):
    """A runtime user must resolve virtual output paths even without a request ContextVar."""
    paths = Paths(tmp_path)
    user_id = "runtime-user"
    thread_id = "thread-runtime-user"
    outputs_dir = paths.sandbox_outputs_dir(thread_id, user_id=user_id)
    outputs_dir.mkdir(parents=True)
    (outputs_dir / "report.md").write_text("ok")

    monkeypatch.setattr(present_file_tool_module, "get_paths", lambda: paths)
    runtime = SimpleNamespace(
        state={"thread_data": {"outputs_path": str(outputs_dir)}},
        context={"thread_id": thread_id, "user_id": user_id},
        config={},
    )

    result = present_file_tool_module.present_file_tool.func(
        runtime=runtime,
        filepaths=["/mnt/user-data/outputs/report.md"],
        tool_call_id="tc-runtime-user",
    )

    assert result.update["artifacts"] == ["/mnt/user-data/outputs/report.md"]
    assert result.update["messages"][0].content == "Successfully presented files"
    assert not paths.sandbox_outputs_dir(thread_id, user_id="default").exists()


def test_present_files_uses_config_thread_id_when_context_missing(tmp_path, monkeypatch):
    outputs_dir = tmp_path / "threads" / "thread-from-config" / "user-data" / "outputs"
    outputs_dir.mkdir(parents=True)
    artifact_path = outputs_dir / "summary.json"
    artifact_path.write_text("{}")

    monkeypatch.setattr(
        present_file_tool_module,
        "get_paths",
        lambda: SimpleNamespace(resolve_virtual_path=lambda thread_id, path: artifact_path),
    )

    runtime = SimpleNamespace(
        state={"thread_data": {"outputs_path": str(outputs_dir)}},
        context={},
        config={"configurable": {"thread_id": "thread-from-config"}},
    )

    result = present_file_tool_module.present_file_tool.func(
        runtime=runtime,
        filepaths=["/mnt/user-data/outputs/summary.json"],
        tool_call_id="tc-config",
    )

    assert result.update["artifacts"] == ["/mnt/user-data/outputs/summary.json"]
    assert result.update["messages"][0].content == "Successfully presented files"


def test_present_files_rejects_paths_outside_outputs(tmp_path):
    outputs_dir = tmp_path / "threads" / "thread-1" / "user-data" / "outputs"
    workspace_dir = tmp_path / "threads" / "thread-1" / "user-data" / "workspace"
    outputs_dir.mkdir(parents=True)
    workspace_dir.mkdir(parents=True)
    leaked_path = workspace_dir / "notes.txt"
    leaked_path.write_text("leak")

    result = present_file_tool_module.present_file_tool.func(
        runtime=_make_runtime(str(outputs_dir)),
        filepaths=[str(leaked_path)],
        tool_call_id="tc-3",
    )

    assert "artifacts" not in result.update
    assert result.update["messages"][0].content == f"Error: Only files in /mnt/user-data/outputs can be presented: {leaked_path}"


def test_intermediate_outputs_keep_artifact_state_and_normalize_receipts(tmp_path):
    outputs = tmp_path / "threads" / "thread-1" / "user-data" / "outputs"
    outputs.mkdir(parents=True)
    draft = outputs / "preview.xml"
    final = outputs / "result.xml"
    draft.write_text("<order/>", encoding="utf-8")
    final.write_text("<order/>", encoding="utf-8")
    mark = {str(draft): "a" * 64}
    result = present_file_tool_module.present_file_tool.func(
        runtime=_make_runtime(str(outputs)),
        filepaths=[str(draft), str(final)],
        tool_call_id="draft",
        intermediate_sha256=mark,
    )
    assert result.update["artifacts"] == [
        "/mnt/user-data/outputs/preview.xml",
        "/mnt/user-data/outputs/result.xml",
    ]
    assert result.update["messages"][0].additional_kwargs[present_file_tool_module.INTERMEDIATE_ARTIFACTS_KEY] == [{"path": "/mnt/user-data/outputs/preview.xml", "sha256": "a" * 64}]
    promoted = present_file_tool_module.present_file_tool.func(
        runtime=_make_runtime(str(outputs)),
        filepaths=[str(draft)],
        tool_call_id="final",
    )
    assert promoted.update["artifacts"] == ["/mnt/user-data/outputs/preview.xml"]
    assert present_file_tool_module.INTERMEDIATE_ARTIFACTS_KEY not in promoted.update["messages"][0].additional_kwargs


@pytest.mark.parametrize("case", ["bad_digest", "unknown_path", "other_thread"])
def test_intermediate_marking_does_not_expand_path_authority(tmp_path, case):
    outputs = tmp_path / "threads" / "thread-1" / "user-data" / "outputs"
    outputs.mkdir(parents=True)
    other = tmp_path / "threads" / "thread-2" / "user-data" / "outputs"
    other.mkdir(parents=True)
    own = str(outputs / "report.xml")
    foreign = str(other / "report.xml")
    path = foreign if case == "other_thread" else own
    marker = {foreign if case == "unknown_path" else path: "not-a-digest" if case == "bad_digest" else "a" * 64}
    result = present_file_tool_module.present_file_tool.func(
        runtime=_make_runtime(str(outputs)),
        filepaths=[path],
        tool_call_id="invalid",
        intermediate_sha256=marker,
    )
    assert "artifacts" not in result.update
    assert result.update["messages"][0].content.startswith("Error:")
    assert present_file_tool_module.INTERMEDIATE_ARTIFACTS_KEY not in result.update["messages"][0].additional_kwargs
