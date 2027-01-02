"""FileAgentStore — the change-token contract the GitHub registry keys off.

``FileAgentStore.signature()`` must move whenever an agent's effective
definition changes, including a rewrite whose file metadata is unchanged and a
SOUL.md-only edit (SQL store is covered in ``test_agent_store_sql.py``).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from deerflow.persistence.agents.file import FileAgentStore


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FileAgentStore:
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    from deerflow.config import paths as paths_module

    monkeypatch.setattr(paths_module, "_paths", None)
    return FileAgentStore()


def _config_path(user_id: str, name: str) -> Path:
    from deerflow.config.agents_config import resolve_agent_dir

    return resolve_agent_dir(name, user_id=user_id) / "config.yaml"


def test_signature_changes_on_mutation(store: FileAgentStore) -> None:
    empty = store.signature()
    store.create("x", {"name": "x"}, "soul", user_id="u1")
    after_create = store.signature()
    assert after_create != empty

    # A no-op read does not change the token.
    assert store.signature() == after_create

    store.update("x", {"name": "x", "description": "changed"}, None, user_id="u1")
    after_config = store.signature()
    assert after_config != after_create

    store.update("x", None, "new soul", user_id="u1")
    after_soul = store.signature()
    assert after_soul != after_config

    store.delete("x", user_id="u1")
    assert store.signature() != after_soul


def test_signature_changes_when_rewrite_preserves_mtime_and_size(store: FileAgentStore) -> None:
    store.create("x", {"name": "x", "description": "before"}, "soul", user_id="u1")
    config = _config_path("u1", "x")
    metadata = config.stat()
    before = store.signature()

    store.update("x", {"name": "x", "description": "after!"}, None, user_id="u1")
    os.utime(config, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
    assert config.stat().st_size == metadata.st_size
    assert config.stat().st_mtime_ns == metadata.st_mtime_ns

    assert store.get("x", user_id="u1").description == "after!"
    assert store.signature() != before


def test_signature_changes_on_soul_only_edit(store: FileAgentStore) -> None:
    store.create("x", {"name": "x"}, "first soul", user_id="u1")
    before = store.signature()

    store.update("x", None, "second soul", user_id="u1")
    assert store.get_soul("x", user_id="u1") == "second soul"
    after_edit = store.signature()
    assert after_edit != before

    # Compare deletion against the edited state, not the first one: `before`
    # would already differ after the edit even if deletion did not move it.
    soul_path = _config_path("u1", "x").with_name("SOUL.md")
    soul_path.unlink()
    assert store.get_soul("x", user_id="u1") is None
    assert store.signature() != after_edit


def test_signature_keeps_config_digest_when_soul_unreadable(store: FileAgentStore) -> None:
    store.create("x", {"name": "x", "description": "before"}, "soul", user_id="u1")
    soul_path = _config_path("u1", "x").with_name("SOUL.md")
    soul_path.unlink()
    soul_path.mkdir()  # a directory makes read_bytes() fail with OSError on every OS

    before = store.signature()
    assert before  # list_all() still exposes this agent, so the token must keep it

    store.update("x", {"name": "x", "description": "after!"}, None, user_id="u1")
    assert store.get("x", user_id="u1").description == "after!"
    assert store.signature() != before


def test_create_non_directory_parent_raises_os_error(store: FileAgentStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A regular file at the agents root must raise OSError, not AgentExistsError (409)."""
    agents_root = tmp_path / "users" / "u1" / "agents"
    agents_root.parent.mkdir(parents=True)
    agents_root.write_text("not a directory", encoding="utf-8")

    with pytest.raises(OSError):
        store.create("fresh", {"name": "fresh"}, "soul", user_id="u1")

    # On POSIX, mkdir(parents=True) raises NotADirectoryError rather than Windows'
    # FileExistsError; also exercise the FileExistsError branch directly so Linux CI
    # covers the non-directory ancestor guard.
    def _windows_style_mkdir(self: Path, *args, **kwargs) -> None:
        raise FileExistsError(17, "File exists", str(agents_root))

    monkeypatch.setattr(Path, "mkdir", _windows_style_mkdir)
    with pytest.raises(FileExistsError):
        store.create("fresh", {"name": "fresh"}, "soul", user_id="u1")
