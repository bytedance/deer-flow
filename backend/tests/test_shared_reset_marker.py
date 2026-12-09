"""Shared cache-reset markers for Gateway processes that share one config directory.

``deerflow.config.shared_reset_marker`` is the generic helper behind the MCP
tools-cache reset (``.<extensions config>.mcp-cache-reset.json``) and the skills
prompt-cache reset (``.<extensions config>.skills-cache-reset.json``). A writer
publishes a fresh random generation with an atomic replace; every other process
compares the marker's ``(mtime, size, sha256)`` signature on its next lookup.
These tests drive two trackers side by side to simulate two Gateway processes
sharing one marker file.
"""

from __future__ import annotations

import errno
import io
import json
import multiprocessing
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import normalize

import pytest
from support.symlinks import symlink_or_skip

import deerflow.config.shared_reset_marker as shared_reset_marker_module
from deerflow.config.extensions_config import ExtensionsConfig, atomic_write_extensions_config
from deerflow.config.file_signature import get_config_signature
from deerflow.config.shared_reset_marker import (
    SharedResetChange,
    SharedResetMarker,
    SharedResetMarkerTracker,
    resolve_shared_config_path,
)
from deerflow.utils.host_paths import normalized_filename, path_component_length, path_component_limit


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "extensions_config.json"
    path.write_text(json.dumps({"mcpServers": {}, "skills": {}}), encoding="utf-8")
    return path


def _tracker(marker: SharedResetMarker, config_path: Path | None, clock: _Clock, **kwargs) -> SharedResetMarkerTracker:
    return SharedResetMarkerTracker(marker, resolve_config_path=lambda: config_path, clock=clock, **kwargs)


def test_marker_path_is_hidden_sibling_of_the_config(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")

    assert marker.path_for(config_path) == config_path.parent / ".extensions_config.json.skills-cache-reset.json"


@pytest.mark.skipif(not hasattr(os, "O_PATH") or not Path("/proc/self/fd").is_dir(), reason="requires Linux procfs descriptor paths")
@pytest.mark.parametrize("filename", ["extensions_config.json", "Extensions_Config.json", "café.json"])
def test_marker_lookup_uses_exact_entry_without_enumerating_siblings(tmp_path, filename, monkeypatch):
    marker = SharedResetMarker("mcp-cache-reset")
    config_path = tmp_path / filename
    config_path.write_text("{}", encoding="utf-8")
    real_listdir = os.listdir

    def list_non_config_directory(path):
        assert path != config_path.parent
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", list_non_config_directory)
    reader = _tracker(marker, config_path, _Clock(), poll_interval_seconds=0)
    assert reader.poll() is None
    generation = marker.publish(config_path)
    assert reader.poll() == SharedResetChange(None, generation)


def test_marker_path_follows_a_symlinked_config(tmp_path: Path, config_path: Path) -> None:
    link = tmp_path / "linked" / "extensions_config.json"
    link.parent.mkdir()
    symlink_or_skip(link, config_path)

    assert SharedResetMarker("skills-cache-reset").path_for(link) == config_path.parent / ".extensions_config.json.skills-cache-reset.json"


@pytest.mark.skipif(os.name != "nt", reason="requires ordinary Win32 path aliases")
@pytest.mark.parametrize("suffix", [".", " "])
def test_publish_and_read_share_the_marker_across_win32_aliases(config_path: Path, suffix: str) -> None:
    alias = config_path.with_name(config_path.name + suffix)
    if not alias.exists() or not alias.samefile(config_path):
        pytest.skip("volume keeps the suffix as part of the filename")
    marker = SharedResetMarker("skills-cache-reset")

    generation = marker.publish(alias)

    for path in (alias, config_path):
        payload, signature = marker.read(path)
        assert payload is not None and payload.generation == generation
        assert signature is not None


@pytest.mark.parametrize("suffix", ["", "has/slash", "has\\backslash", ".."])
def test_marker_rejects_unsafe_suffixes(suffix: str) -> None:
    with pytest.raises(ValueError):
        SharedResetMarker(suffix)


def test_publish_writes_an_atomic_json_marker(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")

    generation = marker.publish(config_path, user_id="alice")

    marker_path = marker.path_for(config_path)
    payload = json.loads(marker_path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["generation"] == generation
    assert payload["previous_generation"] is None
    assert payload["user_id"] == "alice"
    assert payload["published_at"]
    assert not list(config_path.parent.glob(".extensions-config.*.tmp"))


def test_publish_does_not_follow_a_new_symlink_at_the_locked_destination(tmp_path, config_path):
    live = tmp_path / "live.json"
    live.write_bytes(config_path.read_bytes())
    staged = tmp_path / "staged.json"
    symlink_or_skip(staged, live)

    class RotateAfterLock(SharedResetMarker):
        def publish_locked(self, target, *, user_id=None):
            staged.replace(target)
            return super().publish_locked(target, user_id=user_id)

    marker = RotateAfterLock("mcp-cache-reset")
    with pytest.raises(OSError) as failure:
        marker.publish(config_path)
    assert failure.value.errno == errno.ESTALE
    assert marker.read(live) == (None, None)


@pytest.mark.skipif(os.name == "nt", reason="requires a byte-based component limit")
def test_writable_legacy_marker_remains_shared_during_upgrade_and_rollback(tmp_path: Path) -> None:
    class LegacyMarker(SharedResetMarker):
        def _path_for_target(self, config_path: Path) -> Path:
            return config_path.with_name(f".{config_path.name}.{self.suffix}.json")

    config = tmp_path / ("é" * 77 + ".json")
    config.write_text("{}", encoding="utf-8")
    legacy = LegacyMarker("mcp-cache-reset")
    current = SharedResetMarker("mcp-cache-reset")
    legacy_path = legacy.path_for(config)
    if not path_component_length(legacy_path.name) <= path_component_limit(tmp_path) < path_component_length(normalize("NFD", legacy_path.name)):
        pytest.skip("requires a writable legacy name whose decomposed spelling exceeds the limit")
    try:
        legacy_path.touch()
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        pytest.skip("volume rejects the legacy marker spelling")

    clock = _Clock()
    legacy_reader = _tracker(legacy, config, clock, poll_interval_seconds=0)
    current_reader = _tracker(current, config, clock, poll_interval_seconds=0)
    assert legacy_reader.poll() is None
    assert current_reader.poll() is None
    upgrade = current.publish(config, user_id="alice")
    assert legacy_reader.poll() == SharedResetChange(user_ids=frozenset({"alice"}), generation=upgrade)
    assert current_reader.poll() == SharedResetChange(user_ids=frozenset({"alice"}), generation=upgrade)
    rollback = legacy.publish(config, user_id="bob")
    assert current_reader.poll() == SharedResetChange(user_ids=frozenset({"bob"}), generation=rollback)
    assert config.read_text(encoding="utf-8") == "{}"


def test_publish_supports_a_config_at_the_component_limit(tmp_path: Path) -> None:
    limit = path_component_limit(tmp_path)
    config = tmp_path / ("a" * (limit - len(".json")) + ".json")
    config.write_text("{}", encoding="utf-8")
    mcp = SharedResetMarker("mcp-cache-reset")
    skills = SharedResetMarker("skills-cache-reset")

    for marker in (mcp, skills):
        generation = marker.publish(config)
        payload, signature = marker.read(config)
        assert payload is not None and payload.generation == generation
        assert signature is not None
        assert path_component_length(marker.path_for(config).name) <= limit
    assert mcp.path_for(config) != skills.path_for(config)


def test_distinct_case_variants_have_independent_markers(tmp_path: Path) -> None:
    first = tmp_path / "Config.json"
    second = tmp_path / "config.json"
    first.write_text("{}", encoding="utf-8")
    if second.exists() and second.samefile(first):
        pytest.skip("volume folds case")
    second.write_text("{}", encoding="utf-8")
    marker = SharedResetMarker("mcp-cache-reset")

    first_generation = marker.publish(first)
    assert marker.read(second) == (None, None)
    second_generation = marker.publish(second)
    for path, generation in ((first, first_generation), (second, second_generation)):
        payload, _ = marker.read(path)
        assert payload is not None and payload.generation == generation


@pytest.mark.parametrize("first_name", ["Config.json", "Con\u00adfig.json"])
def test_separate_hard_link_entries_have_independent_markers(tmp_path: Path, first_name: str) -> None:
    first = tmp_path / first_name
    second = tmp_path / "config.json"
    first.write_text("{}", encoding="utf-8")
    if second.exists():
        pytest.skip("volume aliases the two names")
    try:
        second.hardlink_to(first)
    except OSError:
        pytest.skip("volume does not support hard links")

    marker = SharedResetMarker("mcp-cache-reset")
    generation = marker.publish(first)
    assert marker.read(second) == (None, None)

    # Atomic replacement updates one directory entry, causing the two configs
    # to diverge. The first entry still sees its original marker afterwards.
    atomic_write_extensions_config(first, {"skills": {}})
    assert not first.samefile(second)
    assert json.loads(second.read_text(encoding="utf-8")) == {}
    payload, _ = marker.read(first)
    assert payload is not None and payload.generation == generation


def _publish_scoped_reset(config, suffix, user, ready, resume):
    import deerflow.config.extensions_config as extensions

    write = extensions.atomic_write_extensions_config

    def write_marker(path, data, **kwargs):
        # The publisher has already read previous_generation at this point.
        if ready is not None:
            ready.set()
            if not resume.wait(30):
                raise TimeoutError("peer did not release reset publication")
        return write(path, data, **kwargs)

    extensions.atomic_write_extensions_config = write_marker
    SharedResetMarker(suffix).publish(config, user_id=user)


@pytest.mark.parametrize("suffix", ["skills-cache-reset", "mcp-cache-reset"])
def test_concurrent_scoped_resets_for_hard_links_with_different_folds(tmp_path, monkeypatch, suffix):
    from deerflow.agents.lead_agent import prompt
    from deerflow.config.app_config import AppConfig
    from deerflow.utils.file_lock import advisory_lock_path

    first, second = (tmp_path / name for name in ("ı.json", "I.JSON"))
    first.write_text("{}", encoding="utf-8")
    if second.exists():
        pytest.skip("volume aliases the two names")
    try:
        second.hardlink_to(first)
    except OSError:
        pytest.skip("volume does not support hard links")
    assert first.samefile(second)
    assert advisory_lock_path(first) != advisory_lock_path(second)
    marker = SharedResetMarker(suffix)
    alice, bob = (_tracker(marker, path, _Clock(), poll_interval_seconds=0) for path in (first, second))
    assert alice.poll() is None and bob.poll() is None

    if suffix == "skills-cache-reset":
        monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(second))
        skills = tmp_path / "skills"
        skill = skills / "public" / "fixture" / "SKILL.md"
        skill.parent.mkdir(parents=True)

        def edit_skill(description):
            skill.write_text(f"---\nname: fixture\ndescription: {description}\n---\n", encoding="utf-8")

        config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "skills": {"path": str(skills)}})
        monkeypatch.setattr(prompt, "_skills_cache_reset_tracker", _tracker(marker, second, _Clock(), poll_interval_seconds=0))
        edit_skill("before")
        assert [s.description for s in prompt.get_enabled_skills_for_config(config, user_id="bob")] == ["before"]
        edit_skill("after")
        assert [s.description for s in prompt.get_enabled_skills_for_config(config, user_id="bob")] == ["before"]

    ctx = multiprocessing.get_context("spawn")
    ready, resume = ctx.Event(), ctx.Event()
    writer_a = ctx.Process(target=_publish_scoped_reset, args=(first, suffix, "alice", ready, resume))
    writer_b = ctx.Process(target=_publish_scoped_reset, args=(second, suffix, "bob", None, None))
    writer_a.start()
    try:
        assert ready.wait(30), "Alice did not reach marker publication"
        writer_b.start()
        writer_b.join(15)
        assert writer_b.exitcode == 0, "Bob must be able to publish while Alice is paused"
    finally:
        resume.set()
        for writer in (writer_a, writer_b):
            if writer.pid is not None:
                writer.join(15)
                if writer.is_alive():
                    writer.terminate()
                    writer.join(5)
    assert writer_a.exitcode == 0

    if suffix == "skills-cache-reset":
        try:
            assert [s.description for s in prompt.get_enabled_skills_for_config(config, user_id="bob")] == ["after"]
        finally:
            prompt.invalidate_user_skill_cache("bob")
    alice_change, bob_change = alice.poll(), bob.poll()
    assert alice_change is not None and alice_change.user_ids == frozenset({"alice"})
    assert bob_change is not None and bob_change.user_ids == frozenset({"bob"})
    assert marker.path_for(first) != marker.path_for(second)
    first_state, second_state = (marker.read(path)[0] for path in (first, second))
    assert first_state.generation == alice_change.generation and second_state.generation == bob_change.generation
    atomic_write_extensions_config(first, {"skills": {"fixture": {"enabled": False}}})
    assert not first.samefile(second) and json.loads(second.read_text(encoding="utf-8")) == {}
    assert marker.read(first)[0] == first_state and marker.read(second)[0] == second_state


def _require_distinct_backing_names(tmp_path: Path, first_name: str, second_name: str) -> None:
    with TemporaryDirectory(dir=tmp_path) as directory:
        probe = Path(directory)
        first, second = probe / first_name, probe / second_name
        with first.open("x", encoding="utf-8") as stream:
            stream.write("first")
        try:
            with second.open("x", encoding="utf-8") as stream:
                stream.write("second")
        except FileExistsError:
            pytest.skip("backing volume aliases names the fixture needs to keep distinct")
        if first.samefile(second) or first.read_text(encoding="utf-8") != "first" or second.read_text(encoding="utf-8") != "second":
            pytest.skip("backing volume does not provide independent entries for the fixture names")


def _alias_volume(tmp_path, monkeypatch, *, decomposition=False, folding=False, strict_decomposition=False, preserve_case=False):
    """Map a single directory's lookups onto real files and directory entries."""
    root = tmp_path.resolve()
    limit = os.pathconf(root, "PC_NAME_MAX")

    def backing_path(path):
        if isinstance(path, int):
            return path
        candidate = Path(os.fsdecode(path))
        if candidate.parent != root:
            return path
        name = folding(candidate.name) if folding else candidate.name
        if preserve_case:
            return next((root / entry for entry in os.listdir(root) if folding(entry) == name), candidate)
        if decomposition:
            decomposed = normalize("NFD", name)
            if strict_decomposition and len(os.fsencode(decomposed)) > limit:
                raise OSError(errno.ENAMETOOLONG, "decomposed name exceeds limit", path)
            name = decomposed if len(os.fsencode(decomposed)) <= limit else normalize("NFC", name)
        return root / name

    def lookup(operation):
        def mapped(path, *args, **kwargs):
            return operation(backing_path(path), *args, **kwargs)

        return mapped

    real_replace = os.replace

    def replace(src, dst):
        # Keep the temporary file and atomic kernel rename on the real volume.
        destination = backing_path(dst)
        real_replace(backing_path(src), destination)
        if preserve_case and Path(dst) != destination:
            # Some casefold volumes store the replacement's requested spelling.
            real_replace(destination, dst)

    for name in ("stat", "lstat", "open"):
        monkeypatch.setattr(os, name, lookup(getattr(os, name)))
    monkeypatch.setattr(io, "open", lookup(io.open))
    monkeypatch.setattr(os, "replace", replace)
    real_resolve = Path.resolve

    def resolve(path, *args, **kwargs):
        # The kernel name transform leaves the configured spelling visible.
        if path.parent == root:
            return path
        return real_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    return root


@pytest.mark.skipif(os.name == "nt", reason="byte-limited POSIX lookup shim")
@pytest.mark.parametrize("count", [70, 77, 115])
@pytest.mark.parametrize("folding", [None, str.casefold])
@pytest.mark.parametrize("suffix", ["mcp-cache-reset", "skills-cache-reset"])
def test_normalization_aliases_share_publications(tmp_path, monkeypatch, count, folding, suffix):
    if not folding:
        _require_distinct_backing_names(tmp_path, "É.json", "é.json")
    root = _alias_volume(tmp_path, monkeypatch, decomposition=True, folding=folding)
    first = root / ("É" * count + ".json")
    second = root / normalize("NFD", first.name.lower() if folding else first.name)
    first.write_text("{}", encoding="utf-8")
    assert first.samefile(second)
    assert os.path.samestat(first.stat(), second.stat())
    assert any(normalize("NFC", name) == normalize("NFC", second.name) for name in os.listdir(root))
    assert first.with_name(first.name.lower()).exists() == bool(folding)

    marker = SharedResetMarker(suffix)
    a, b = (_tracker(marker, path, _Clock(), poll_interval_seconds=0) for path in (first, second))
    assert a.poll() is None and b.poll() is None
    for writer, reader, tracker, identity in ((first, second, b, "alice"), (second, first, a, "bob")):
        generation = marker.publish(writer, user_id=identity)
        payload, signature = marker.read(reader)
        assert signature is not None and payload is not None and payload.generation == generation
        change = tracker.poll()
        assert change is not None and change.generation == generation
    assert marker.path_for(first).samefile(marker.path_for(second))


@pytest.mark.skipif(os.name == "nt", reason="byte-limited POSIX lookup shim")
def test_normalization_aliases_hash_when_the_filesystem_rejects_the_legacy_name(tmp_path, monkeypatch):
    root = _alias_volume(tmp_path, monkeypatch, decomposition=True, strict_decomposition=True)
    first = root / ("É" * 77 + ".json")
    second = first.with_name(normalize("NFD", first.name))
    first.write_text("{}", encoding="utf-8")
    assert first.samefile(second)
    marker = SharedResetMarker("mcp-cache-reset")
    b = _tracker(marker, second, _Clock(), poll_interval_seconds=0)
    assert b.poll() is None
    generation = marker.publish(first)
    assert b.poll() == SharedResetChange(user_ids=None, generation=generation)
    assert marker.path_for(first) == marker.path_for(second)
    assert marker.path_for(first).name.startswith(".reset-")


@pytest.mark.skipif(os.name == "nt", reason="case-sensitive POSIX backing directory")
def test_case_alias_with_distinct_full_fold_hard_link_keeps_its_marker(tmp_path, monkeypatch):
    first, second, alias = (tmp_path / name for name in ("straße.json", "strasse.json", "STRAẞE.json"))
    _require_distinct_backing_names(tmp_path, first.name, second.name)
    first.write_text("{}", encoding="utf-8")
    second.hardlink_to(first)
    _alias_volume(tmp_path, monkeypatch, folding=str.lower)
    assert first.samefile(alias) and first.samefile(second)
    marker = SharedResetMarker("mcp-cache-reset")
    b = _tracker(marker, first, _Clock(), poll_interval_seconds=0)
    assert b.poll() is None
    generation = marker.publish(alias)
    atomic_write_extensions_config(first, {"skills": {}})
    assert not first.samefile(second)
    assert b.poll() == SharedResetChange(user_ids=None, generation=generation)
    assert marker.read(second) == (None, None)


@pytest.mark.skipif(os.name == "nt", reason="POSIX lookup shim")
def test_ignorable_alias_selects_the_matching_entry_among_hard_links(tmp_path, monkeypatch):
    first, second, alias = (tmp_path / name for name in ("Á.json", "À.json", "A\u0301\u00ad.json"))
    _require_distinct_backing_names(tmp_path, first.name, second.name)
    first.write_text("{}", encoding="utf-8")
    second.hardlink_to(first)
    _alias_volume(tmp_path, monkeypatch, folding=lambda name: normalized_filename(Path(name)), preserve_case=True)
    assert first.samefile(alias) and first.samefile(second)
    marker = SharedResetMarker("skills-cache-reset")
    tracker = _tracker(marker, first, _Clock(), poll_interval_seconds=0)
    assert tracker.poll() is None
    generation = marker.publish(alias)
    assert marker.read(second) == (None, None)
    assert tracker.poll() == SharedResetChange(None, generation)


@pytest.mark.skipif(os.name == "nt", reason="byte-limited case-sensitive backing directory")
def test_casefold_rename_keeps_pending_marker_across_the_length_boundary(tmp_path, monkeypatch):
    _require_distinct_backing_names(tmp_path, "Ⱥ.json", "ⱥ.json")
    root = _alias_volume(tmp_path, monkeypatch, folding=str.casefold, preserve_case=True)
    first = root / ("Ⱥ" * 82 + ".json")
    alias = first.with_name(first.name.casefold())
    first.write_text("{}", encoding="utf-8")
    assert first.samefile(alias) and first.name in os.listdir(root)
    marker = SharedResetMarker("mcp-cache-reset")
    reader = _tracker(marker, alias, _Clock(), poll_interval_seconds=0)
    assert reader.poll() is None
    generation = marker.publish(first)
    atomic_write_extensions_config(alias, {"skills": {}})
    assert first.samefile(alias) and alias.name in os.listdir(root) and first.name not in os.listdir(root)
    assert reader.poll() == SharedResetChange(user_ids=None, generation=generation)
    assert marker.read(first)[0].generation == generation


@pytest.mark.skipif(os.name == "nt", reason="case-sensitive POSIX hard links")
def test_nfd_hard_link_entries_keep_pending_reset_after_atomic_replace(tmp_path, monkeypatch):
    first, second = (tmp_path / name for name in ("Configé.json", "configé.json"))
    stored_first, stored_second = (tmp_path / normalize("NFD", p.name) for p in (first, second))
    _require_distinct_backing_names(tmp_path, stored_first.name, stored_second.name)
    stored_first.write_text("{}", encoding="utf-8")
    stored_second.hardlink_to(stored_first)
    with monkeypatch.context() as patch:
        _alias_volume(tmp_path, patch, decomposition=True)
        assert first.samefile(second) and os.path.samestat(first.stat(), second.stat())
        assert set(os.listdir(tmp_path)) == {stored_first.name, stored_second.name}
        marker = SharedResetMarker("mcp-cache-reset")
        a, b = (_tracker(marker, path, _Clock(), poll_interval_seconds=0) for path in (first, second))
        assert a.poll() is None and b.poll() is None
        paths = (marker.path_for(first), marker.path_for(second))
        generation = marker.publish(first)
        atomic_write_extensions_config(first, {"skills": {}})
        assert not first.samefile(second)
        assert a.poll() == SharedResetChange(user_ids=None, generation=generation)
        assert b.poll() is None
        assert (marker.path_for(first), marker.path_for(second)) == paths
        assert paths[0] != paths[1]
        assert marker.read(second) == (None, None)
        peer = marker.publish(second)
        assert b.poll() == SharedResetChange(user_ids=None, generation=peer)
        assert a.poll() is None


@pytest.mark.skipif(os.name != "nt", reason="requires native Win32 name resolution")
def test_win32_case_alias_of_normalization_distinct_hard_link_is_independent(tmp_path):
    first = tmp_path / "E\N{COMBINING ACUTE ACCENT}xtensions.json"
    other = tmp_path / "ÉXTENSIONS.JSON"
    first.write_text("{}", encoding="utf-8")
    assert not other.exists()
    os.link(first, other)
    assert first.samefile(other) and os.path.samestat(first.stat(), other.stat())
    assert other.with_name("Éxtensions.json").resolve(strict=True).name == other.name
    marker = SharedResetMarker("mcp-cache-reset")
    a, b = (_tracker(marker, path, _Clock(), poll_interval_seconds=0) for path in (first, other))
    assert a.poll() is None and b.poll() is None
    generation = marker.publish(first)
    atomic_write_extensions_config(first, {"skills": {}})
    assert not first.samefile(other)
    assert a.poll() == SharedResetChange(user_ids=None, generation=generation)
    assert b.poll() is None
    assert marker.read(other) == (None, None)


def test_long_case_aliases_share_a_marker_if_they_share_a_file(tmp_path: Path) -> None:
    first = tmp_path / ("Ⱥ" * 82 + ".json")
    second = tmp_path / ("ⱥ" * 82 + ".json")
    first.write_text("{}", encoding="utf-8")
    if not second.exists() or not second.samefile(first):
        pytest.skip("volume does not fold these Unicode case aliases")
    marker = SharedResetMarker("mcp-cache-reset")

    generation = marker.publish(first)

    payload, _ = marker.read(second)
    assert payload is not None and payload.generation == generation


def test_publish_chains_the_previous_generation_and_omits_user_id_for_global_resets(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")

    first = marker.publish(config_path, user_id="alice")
    second = marker.publish(config_path)

    payload = json.loads(marker.path_for(config_path).read_text(encoding="utf-8"))
    assert first != second
    assert payload["generation"] == second
    assert payload["previous_generation"] == first
    assert "user_id" not in payload


def test_read_tolerates_missing_and_malformed_markers(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")

    assert marker.read(config_path) == (None, None)
    assert marker.current_signature(config_path) is None
    assert marker.current_signature(None) is None

    marker_path = marker.path_for(config_path)
    marker_path.write_text("{not json", encoding="utf-8")
    payload, signature = marker.read(config_path)
    assert payload is None
    assert signature == get_config_signature(marker_path)


def test_two_processes_share_one_marker(config_path: Path) -> None:
    """Process A publishes; process B sees the invalidation on its next poll."""
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    process_a = _tracker(marker, config_path, clock)
    process_b = _tracker(marker, config_path, clock)

    # Both processes adopt the current state (no marker yet) without a reset.
    assert process_a.poll() is None
    assert process_b.poll() is None

    generation = marker.publish(config_path)
    process_a.note_own_publication(generation)
    clock.advance(1.0)

    assert process_a.poll() is None, "the publishing process already refreshed itself"
    change = process_b.poll()
    assert change == SharedResetChange(user_ids=None, generation=generation)
    clock.advance(1.0)
    assert process_b.poll() is None, "an observed generation is not reported twice"


def test_user_scoped_publication_is_reported_with_its_user(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    process_b = _tracker(marker, config_path, clock)
    assert process_b.poll() is None

    generation = marker.publish(config_path, user_id="alice")
    clock.advance(1.0)

    assert process_b.poll() == SharedResetChange(user_ids=frozenset({"alice"}), generation=generation)


def test_multiple_publications_between_polls_fall_back_to_a_global_reset(config_path: Path) -> None:
    """Only the latest marker survives, so a skipped generation widens the reset."""
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    process_b = _tracker(marker, config_path, clock)
    assert process_b.poll() is None

    marker.publish(config_path, user_id="alice")
    generation = marker.publish(config_path, user_id="bob")
    clock.advance(1.0)

    assert process_b.poll() == SharedResetChange(user_ids=None, generation=generation)


def test_own_publication_with_an_interleaved_foreign_write_still_resets(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    process_a = _tracker(marker, config_path, clock)
    assert process_a.poll() is None

    process_a.note_own_publication(marker.publish(config_path, user_id="alice"))
    foreign = marker.publish(config_path, user_id="bob")
    clock.advance(1.0)

    assert process_a.poll() == SharedResetChange(user_ids=None, generation=foreign)


def test_poll_is_throttled_to_one_stat_per_interval(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    reads: list[Path] = []
    original = shared_reset_marker_module.read_config_with_signature

    def _counting_read(path: Path):
        reads.append(path)
        return original(path)

    marker.publish(config_path)
    monkeypatch.setattr(shared_reset_marker_module, "read_config_with_signature", _counting_read)
    tracker = _tracker(marker, config_path, clock, poll_interval_seconds=1.0)

    assert tracker.poll() is None
    assert len(reads) == 1
    clock.advance(0.5)
    tracker.poll()
    tracker.poll()
    assert len(reads) == 1, "no repeated stat inside the throttle window"
    clock.advance(0.5)
    tracker.poll()
    assert len(reads) == 2


def test_change_inside_the_throttle_window_is_seen_on_the_next_interval(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    tracker = _tracker(marker, config_path, clock)
    assert tracker.poll() is None

    generation = marker.publish(config_path)
    clock.advance(0.2)
    assert tracker.poll() is None, "throttled: the stat is skipped"
    clock.advance(0.8)
    assert tracker.poll() == SharedResetChange(user_ids=None, generation=generation)


def test_tracker_without_a_config_path_never_reports_a_change(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    tracker = _tracker(marker, None, clock)

    assert tracker.poll() is None
    marker.publish(config_path)
    clock.advance(1.0)
    assert tracker.poll() is None


def test_marker_deleted_after_adoption_is_a_global_reset(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    marker.publish(config_path)
    tracker = _tracker(marker, config_path, clock)
    assert tracker.poll() is None

    marker.path_for(config_path).unlink()
    clock.advance(1.0)

    assert tracker.poll() == SharedResetChange(user_ids=None, generation=None)


def test_malformed_marker_is_a_global_reset(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    tracker = _tracker(marker, config_path, clock)
    assert tracker.poll() is None

    marker.path_for(config_path).write_text("{not json", encoding="utf-8")
    clock.advance(1.0)

    assert tracker.poll() == SharedResetChange(user_ids=None, generation=None)


def test_config_path_switch_after_adoption_is_a_global_reset(tmp_path: Path, config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    current = {"path": None}
    tracker = SharedResetMarkerTracker(marker, resolve_config_path=lambda: current["path"], clock=clock)
    assert tracker.poll() is None

    current["path"] = config_path
    clock.advance(1.0)

    assert tracker.poll() == SharedResetChange(user_ids=None, generation=None)


@pytest.mark.skipif(os.name != "nt", reason="requires a case-sensitive NTFS directory")
def test_switch_between_case_distinct_ntfs_targets_retires_cache(tmp_path):
    result = subprocess.run(["fsutil", "file", "setCaseSensitiveInfo", str(tmp_path), "enable"], capture_output=True, check=False)
    if result.returncode:
        pytest.skip("cannot enable case-sensitive names on this NTFS directory")

    first = tmp_path / "Config.json"
    second = tmp_path / "config.json"
    first.write_text("{}", encoding="utf-8")
    second.write_bytes(first.read_bytes())
    assert not first.samefile(second)
    configured = first
    marker = SharedResetMarker("skills-cache-reset")
    tracker = SharedResetMarkerTracker(marker, resolve_config_path=lambda: configured, poll_interval_seconds=0)
    assert tracker.poll() is None
    configured = second
    assert tracker.poll() == SharedResetChange(user_ids=None, generation=None)


def test_symlink_rotation_before_poll_retires_the_previous_config_cache(tmp_path, config_path):
    link = tmp_path / "current.json"
    symlink_or_skip(link, config_path)
    replacement = tmp_path / "new.json"
    replacement.write_bytes(config_path.read_bytes())
    marker = SharedResetMarker("skills-cache-reset")
    observer = _tracker(marker, link, _Clock(), poll_interval_seconds=0)
    assert observer.poll() is None

    marker.publish(link)
    staged_link = tmp_path / "staged.json"
    symlink_or_skip(staged_link, replacement)
    staged_link.replace(link)
    assert marker.read(link) == (None, None)
    assert observer.poll() == SharedResetChange(user_ids=None, generation=None)
    assert observer.poll() is None


def test_reset_forgets_the_observed_state(config_path: Path) -> None:
    marker = SharedResetMarker("skills-cache-reset")
    clock = _Clock()
    tracker = _tracker(marker, config_path, clock)
    assert tracker.poll() is None
    marker.publish(config_path)

    tracker.reset()

    assert tracker.poll() is None, "after a reset the first poll adopts silently"
    clock.advance(1.0)
    assert tracker.poll() is None


def test_resolve_shared_config_path_treats_a_missing_explicit_file_as_unconfigured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = tmp_path / "missing.json"
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(missing))

    with pytest.raises(FileNotFoundError):
        ExtensionsConfig.resolve_config_path()
    assert resolve_shared_config_path() is None


def test_resolve_shared_config_path_returns_the_explicit_file(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(config_path))

    assert resolve_shared_config_path() == config_path
