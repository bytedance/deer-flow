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
import json
import os
from pathlib import Path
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
from deerflow.utils.host_paths import path_component_length, path_component_limit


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
    assert not list(config_path.parent.glob(f".{marker_path.name}.*.tmp"))


@pytest.mark.skipif(os.name == "nt", reason="requires a byte-based component limit")
def test_writable_legacy_marker_remains_shared_during_upgrade_and_rollback(tmp_path: Path) -> None:
    class LegacyMarker(SharedResetMarker):
        def path_for(self, config_path: Path) -> Path:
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
