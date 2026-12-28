import copy
import dataclasses
import itertools
import logging
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from deerflow.agents.memory.backends.deermem.deermem.config import DeerMemConfig
from deerflow.agents.memory.backends.deermem.deermem.core import updater as updater_module
from deerflow.agents.memory.backends.deermem.deermem.core.eviction import FactEvictionDecision
from deerflow.agents.memory.backends.deermem.deermem.core.storage import MemoryStorage
from deerflow.agents.memory.backends.deermem.deermem.core.updater import MemoryUpdater, _extract_text, _normalize_memory_update_data
from deerflow.agents.memory.manager import _host_default_extraction_callback


def _memory(facts: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "version": "1.0",
        "revision": 0,
        "lastUpdated": "",
        "user": {
            "workContext": {"summary": "", "updatedAt": ""},
            "personalContext": {"summary": "", "updatedAt": ""},
            "topOfMind": {"summary": "", "updatedAt": ""},
        },
        "history": {
            "recentMonths": {"summary": "", "updatedAt": ""},
            "earlierContext": {"summary": "", "updatedAt": ""},
            "longTermBackground": {"summary": "", "updatedAt": ""},
        },
        "facts": copy.deepcopy(facts or []),
    }


class _Storage(MemoryStorage):
    def load(self, agent_name: str | None = None, *, user_id: str | None = None) -> dict[str, object]:
        return _memory()

    def reload(self, agent_name: str | None = None, *, user_id: str | None = None) -> dict[str, object]:
        return self.load(agent_name, user_id=user_id)

    def save(
        self,
        memory_data: dict[str, object],
        agent_name: str | None = None,
        *,
        user_id: str | None = None,
        expected_revision: int | None = None,
    ) -> bool:
        return True


def _updater(**config_overrides: object) -> MemoryUpdater:
    config = DeerMemConfig()
    for key, value in config_overrides.items():
        setattr(config, key, value)
    return MemoryUpdater(config, _Storage(), llm=None)


def _fact(content: str, **overrides: object) -> dict[str, object]:
    fact: dict[str, object] = {
        "content": content,
        "category": "preference",
        "confidence": 0.9,
        "scope": "user",
        "durability": "durable",
        "authority": "descriptive",
    }
    fact.update(overrides)
    return fact


def _stored_fact(fact_id: str, content: str) -> dict[str, object]:
    return {
        "id": fact_id,
        "content": content,
        "category": "preference",
        "confidence": 0.9,
        "createdAt": "2026-01-01T00:00:00Z",
        "source": "thread-old",
    }


def test_normalize_preserves_extraction_only_classification_fields() -> None:
    normalized = _normalize_memory_update_data(
        {
            "user": {},
            "history": {},
            "newFacts": [_fact("User prefers concise answers")],
            "factsToRemove": [],
        }
    )

    assert normalized["newFacts"][0]["scope"] == "user"
    assert normalized["newFacts"][0]["durability"] == "durable"
    assert normalized["newFacts"][0]["authority"] == "descriptive"


def test_fact_gate_accepts_only_durable_descriptive_user_facts() -> None:
    updater = _updater(fact_confidence_threshold=0.7)
    metrics: dict[str, object] = {}
    update = {
        "user": {},
        "history": {},
        "factsToRemove": [],
        "newFacts": [
            _fact("accepted"),
            _fact("thread only", scope="thread"),
            _fact("temporary", durability="temporary"),
            _fact("permission", authority="transactional"),
            {"content": "missing labels", "category": "context", "confidence": 0.9},
        ],
    }

    result = updater._apply_updates(_memory(), update, thread_id="thread-new", metrics=metrics)

    assert [fact["content"] for fact in result["facts"]] == ["accepted"]
    assert set(result["facts"][0]) == {"id", "content", "category", "confidence", "createdAt", "source"}
    assert metrics["rejected_by_scope_gate"] == 4
    assert metrics["scope_gate_rejections"] == {
        "facts": {"missing": 1, "scope": 1, "durability": 1, "authority": 1},
        "summaries": {"missing": 0, "scope": 0, "authority": 0},
        "removals": {"missing": 0, "scope": 0, "replacement": 0},
        "consolidations": {"missing": 0, "scope": 0, "durability": 0, "authority": 0},
    }


def test_summary_gate_requires_user_scope_and_descriptive_authority() -> None:
    updater = _updater()
    current = _memory()
    current["user"]["personalContext"]["summary"] = "Existing summary"
    metrics: dict[str, object] = {}
    update = {
        "user": {
            "workContext": {"summary": "User is a software engineer", "shouldUpdate": True, "scope": "user", "authority": "descriptive"},
            "personalContext": {"summary": "Constraint for this PR", "shouldUpdate": True, "scope": "project", "authority": "descriptive"},
            "topOfMind": {"summary": "User granted push access", "shouldUpdate": True, "scope": "user", "authority": "transactional"},
        },
        "history": {
            "recentMonths": {"summary": "Missing authority label", "shouldUpdate": True, "scope": "user"},
        },
        "newFacts": [],
        "factsToRemove": [],
    }

    result = updater._apply_updates(current, update, metrics=metrics)

    assert result["user"]["workContext"]["summary"] == "User is a software engineer"
    assert set(result["user"]["workContext"]) == {"summary", "updatedAt"}
    assert result["user"]["personalContext"]["summary"] == "Existing summary"
    assert result["user"]["topOfMind"]["summary"] == ""
    assert result["history"]["recentMonths"]["summary"] == ""
    assert metrics["scope_gate_rejections"]["summaries"] == {"missing": 1, "scope": 1, "authority": 1}


def test_thread_scoped_removal_cannot_delete_user_fact() -> None:
    updater = _updater()
    current = _memory([_stored_fact("fact_api", "User generally prefers API compatibility")])
    update = {
        "user": {},
        "history": {},
        "newFacts": [],
        "factsToRemove": [{"id": "fact_api", "scope": "thread", "reason": "This PR may break the API"}],
    }

    result = updater._apply_updates(current, update)

    assert [fact["id"] for fact in result["facts"]] == ["fact_api"]


def test_unreasoned_user_scoped_removal_fails_closed() -> None:
    updater = _updater()
    current = _memory([_stored_fact("fact_api", "User generally prefers API compatibility")])
    update = {
        "user": {},
        "history": {},
        "newFacts": [],
        "factsToRemove": [{"id": "fact_api", "scope": "user"}],
    }

    result = updater._apply_updates(current, update)

    assert [fact["id"] for fact in result["facts"]] == ["fact_api"]


def test_paired_removal_is_skipped_when_replacement_fails_scope_gate() -> None:
    updater = _updater(fact_confidence_threshold=0.7)
    current = _memory([_stored_fact("fact_api", "User generally prefers API compatibility")])
    metrics: dict[str, object] = {}
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("This PR may break the API", scope="thread", durability="temporary")],
        "factsToRemove": [
            {
                "id": "fact_api",
                "scope": "user",
                "reason": "Preference changed",
                "replacementFactIndex": 0,
            }
        ],
    }

    result = updater._apply_updates(current, update, metrics=metrics)

    assert [fact["id"] for fact in result["facts"]] == ["fact_api"]
    assert metrics["scope_gate_rejections"]["removals"]["replacement"] == 1


def test_paired_removal_is_skipped_when_replacement_fails_confidence_gate() -> None:
    updater = _updater(fact_confidence_threshold=0.7)
    current = _memory([_stored_fact("fact_api", "User generally prefers API compatibility")])
    metrics: dict[str, object] = {}
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User no longer requires API compatibility", confidence=0.69)],
        "factsToRemove": [
            {
                "id": "fact_api",
                "scope": "user",
                "reason": "Preference changed",
                "replacementFactIndex": 0,
            }
        ],
    }

    result = updater._apply_updates(current, update, metrics=metrics)

    assert [fact["id"] for fact in result["facts"]] == ["fact_api"]
    assert metrics["facts_passed_scope_gate"] == 1
    assert metrics["rejected_low_confidence"] == 1
    assert metrics["scope_gate_rejections"]["removals"]["replacement"] == 1


def test_paired_removal_is_atomic_when_replacement_is_persisted() -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=100)
    current = _memory([_stored_fact("fact_editor", "User prefers Vim")])
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User now prefers VS Code")],
        "factsToRemove": [
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 0,
            }
        ],
    }

    result = updater._apply_updates(current, update)

    assert [fact["content"] for fact in result["facts"]] == ["User now prefers VS Code"]


def test_paired_removal_is_skipped_when_replacement_is_trimmed() -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=1)
    current = _memory([_stored_fact("fact_editor", "User prefers Vim")])
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User now prefers VS Code", confidence=0.8)],
        "factsToRemove": [
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 0,
            }
        ],
    }

    result = updater._apply_updates(current, update)

    assert [fact["content"] for fact in result["facts"]] == ["User prefers Vim"]


@pytest.mark.parametrize("policy", ["confidence", "hybrid-v1"])
# At 0.71 the first trim already evicts the target; it still counts as removed.
@pytest.mark.parametrize("editor_confidence", [0.9, 0.71])
def test_correction_at_capacity_keeps_an_unrelated_fact(policy: str, editor_confidence: float) -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=2, fact_eviction_policy=policy)
    unrelated = {**_stored_fact("fact_zone", "User works in the UTC+9 time zone"), "category": "context", "confidence": 0.8}
    current = _memory([{**_stored_fact("fact_editor", "User prefers Vim"), "confidence": editor_confidence}, unrelated])
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User now prefers VS Code", confidence=0.95)],
        "factsToRemove": [
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 0,
            }
        ],
    }
    metrics: dict[str, object] = {}
    capacity_decisions: list[object] = []

    result = updater._apply_updates(current, update, metrics=metrics, capacity_decisions=capacity_decisions)

    # The correction frees its target's seat, so nothing has to be evicted.
    assert {fact["content"] for fact in result["facts"]} == {"User works in the UTC+9 time zone", "User now prefers VS Code"}
    assert capacity_decisions == []
    assert metrics["mutations_accepted"] == 2


def test_correction_at_capacity_does_not_readmit_a_trimmed_replacement() -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=3, fact_eviction_shadow_enabled=True)
    current = _memory([_stored_fact("fact_editor", "User prefers Vim"), _stored_fact("fact_shell", "User uses bash")])
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User writes Rust", confidence=0.95), _fact("User now prefers VS Code", confidence=0.75)],
        "factsToRemove": [
            {"id": "fact_shell", "scope": "user", "reason": "User no longer uses bash"},
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 1,
            },
        ],
    }

    capacity_decisions: list[tuple[FactEvictionDecision, FactEvictionDecision | None]] = []

    result = updater._apply_updates(current, update, capacity_decisions=capacity_decisions)

    # The trim evicts the replacement, so the editor correction is rejected.
    # The seat the bash removal frees must not store VS Code beside Vim, and
    # the audit still records the replacement's eviction.
    assert {fact["content"] for fact in result["facts"]} == {"User prefers Vim", "User writes Rust"}
    [(decision, shadow)] = capacity_decisions
    [evicted] = decision.evicted
    assert evicted.fact_id not in {"fact_editor", "fact_shell"} | {fact["id"] for fact in result["facts"]}
    assert shadow is not None
    assert shadow.policy == "hybrid-v1"


@pytest.mark.parametrize("policy", ["confidence", "hybrid-v1"])
@pytest.mark.parametrize(
    "rejected_removal",
    [
        # The scope gate rejects this removal.
        {"id": "fact_note_0", "scope": "task", "reason": "Only true for this task", "replacementFactIndex": 1},
        # The trim evicts the replacement, but no other fact contradicts it:
        # the target is the replacement itself, or no stored fact.
        {"id": "fact_zone", "scope": "user", "reason": "Restated", "replacementFactIndex": 1},
        {"id": "fact_missing", "scope": "user", "reason": "Restated", "replacementFactIndex": 1},
    ],
)
def test_correction_at_capacity_refills_a_fact_named_by_a_rejected_removal(policy: str, rejected_removal: dict[str, object]) -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=10, fact_eviction_policy=policy)
    stored = [_stored_fact("fact_editor", "User prefers Vim")]
    stored += [_stored_fact(f"fact_note_{index}", f"User keeps durable note {index}") for index in range(8)]
    stored.append({**_stored_fact("fact_zone", "User works in the UTC+9 time zone"), "category": "context", "confidence": 0.8})
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User now prefers VS Code"), _fact("User works in the UTC+9 time zone", category="context")],
        "factsToRemove": [
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 0,
            },
            # The fact this removal names competes for the freed seat as usual.
            rejected_removal,
        ],
    }
    capacity_decisions: list[object] = []

    result = updater._apply_updates(_memory(stored), update, capacity_decisions=capacity_decisions)

    assert len(result["facts"]) == 10
    assert {"fact_zone", "fact_note_0"} <= {fact["id"] for fact in result["facts"]}
    assert capacity_decisions == []


def test_correction_at_capacity_refills_beside_a_self_named_replacement() -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=3)
    unrelated = {**_stored_fact("fact_zone", "User works in the UTC+9 time zone"), "confidence": 0.8}
    current = _memory([_stored_fact("fact_editor", "User prefers Vim"), unrelated, _stored_fact("fact_tea", "User drinks tea")])
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User now prefers VS Code"), _fact("User drinks tea")],
        "factsToRemove": [
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 0,
            },
            # Only the target holds its own replacement's content, so this
            # removal is rejected and the target is kept.
            {"id": "fact_tea", "scope": "user", "reason": "Restated", "replacementFactIndex": 1},
        ],
    }

    result = updater._apply_updates(current, update)

    assert {fact["content"] for fact in result["facts"]} == {"User works in the UTC+9 time zone", "User drinks tea", "User now prefers VS Code"}


def test_correction_at_capacity_refills_a_replacement_whose_target_another_correction_removes() -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=3)
    unrelated = {**_stored_fact("fact_zone", "User works in the UTC+9 time zone"), "confidence": 0.8}
    current = _memory([_stored_fact("fact_editor", "User prefers Vim"), unrelated])
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User now prefers VS Code"), _fact("User edits config files in Helix", confidence=0.75)],
        "factsToRemove": [
            {"id": "fact_editor", "scope": "user", "reason": "User switched editors", "replacementFactIndex": 0},
            # The trim evicts this replacement, so this removal is rejected,
            # but the first one removes Vim and nothing left contradicts Helix.
            {"id": "fact_editor", "scope": "user", "reason": "User switched editors", "replacementFactIndex": 1},
        ],
    }
    capacity_decisions: list[object] = []

    result = updater._apply_updates(current, update, capacity_decisions=capacity_decisions)

    assert {fact["content"] for fact in result["facts"]} == {"User works in the UTC+9 time zone", "User now prefers VS Code", "User edits config files in Helix"}
    assert capacity_decisions == []


def test_correction_at_capacity_releases_a_replacement_whose_target_wins_no_seat() -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=4)
    stored = [
        _stored_fact("fact_shell", "User uses bash"),
        _stored_fact("fact_mux", "User uses tmux"),
        {**_stored_fact("fact_editor", "User prefers Vim"), "confidence": 0.7},
        {**_stored_fact("fact_zone", "User works in the UTC+9 time zone"), "confidence": 0.75},
    ]
    update = {
        "user": {},
        "history": {},
        "newFacts": [
            _fact("User now prefers VS Code", confidence=0.85),
            _fact("User now works in the UTC+1 time zone", confidence=0.8),
            _fact("User writes Rust", confidence=0.95),
            _fact("User reads poetry", confidence=0.95),
            _fact("User drinks tea", confidence=0.78),
        ],
        "factsToRemove": [
            {"id": "fact_shell", "scope": "user", "reason": "User no longer uses bash"},
            {"id": "fact_mux", "scope": "user", "reason": "User no longer uses tmux"},
            {"id": "fact_editor", "scope": "user", "reason": "User switched editors", "replacementFactIndex": 0},
            {"id": "fact_zone", "scope": "user", "reason": "User moved", "replacementFactIndex": 1},
        ],
    }
    capacity_decisions: list[tuple[FactEvictionDecision, FactEvictionDecision | None]] = []

    result = updater._apply_updates(_memory(stored), update, capacity_decisions=capacity_decisions)

    # The trim evicts both replacements and both targets, so both corrections
    # are rejected. Vim wins neither freed seat, which releases VS Code. VS
    # Code then outranks the old time zone, which releases the new one.
    assert {fact["content"] for fact in result["facts"]} == {"User writes Rust", "User reads poetry", "User now prefers VS Code", "User now works in the UTC+1 time zone"}
    [(decision, _)] = capacity_decisions
    assert len(decision.evicted) == 3
    assert {"fact_editor", "fact_zone"} < {item.fact_id for item in decision.evicted}


def test_correction_at_capacity_keeps_the_first_trim_when_a_refit_drops_a_kept_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=2)
    unrelated = {**_stored_fact("fact_zone", "User works in the UTC+9 time zone"), "confidence": 0.8}
    other = {**_stored_fact("fact_tea", "User drinks tea"), "confidence": 0.75}
    current = _memory([_stored_fact("fact_editor", "User prefers Vim"), unrelated, other])
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User now prefers VS Code")],
        "factsToRemove": [
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 0,
            }
        ],
    }
    select = updater_module.select_facts_for_capacity
    calls: list[int] = []

    def select_with_a_changed_ranking(facts, **kwargs):
        # Both passes share one scoring snapshot, so this cannot happen today;
        # the guard keeps the replacement if the ranking ever changes.
        calls.append(len(facts))
        decision = select(facts, **kwargs)
        if len(calls) == 2:
            decision = dataclasses.replace(decision, kept=[fact for fact in facts if fact["content"] != "User now prefers VS Code"])
        return decision

    monkeypatch.setattr(updater_module, "select_facts_for_capacity", select_with_a_changed_ranking)

    result = updater._apply_updates(current, update)

    assert calls == [4, 3]
    assert [fact["content"] for fact in result["facts"]] == ["User now prefers VS Code"]


def test_correction_at_capacity_refill_ignores_a_search_between_the_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    class _RacingStorage(_Storage):
        def __init__(self) -> None:
            self.usage_reads = 0

        def get_fact_usage(self, *, agent_name: str, user_id: str | None = None) -> dict[str, dict[str, object]]:
            # A memory_search after the first read heats the two facts the
            # first trim evicted.
            self.usage_reads += 1
            if self.usage_reads == 1:
                return {}
            searched_at = datetime.now(UTC).isoformat()
            return {fact_id: {"accessHeat": 50, "lastAccessedAt": searched_at} for fact_id in ("fact_zone", "fact_note_7")}

    config = DeerMemConfig()
    config.fact_confidence_threshold = 0.7
    config.max_facts = 10
    config.fact_eviction_policy = "hybrid-v1"
    storage = _RacingStorage()
    stored = [_stored_fact("fact_editor", "User prefers Vim")]
    stored += [_stored_fact(f"fact_note_{index}", f"User keeps durable note {index}") for index in range(8)]
    stored.append({**_stored_fact("fact_zone", "User works in the UTC+9 time zone"), "confidence": 0.8})
    update = {
        "user": {},
        "history": {},
        "newFacts": [_fact("User now prefers VS Code"), _fact("User reads poetry", confidence=0.75)],
        "factsToRemove": [
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 0,
            }
        ],
    }

    select = updater_module.select_facts_for_capacity
    clocks: list[object] = []

    def select_and_record_clock(facts, **kwargs):
        clocks.append(kwargs.get("now"))
        return select(facts, **kwargs)

    monkeypatch.setattr(updater_module, "select_facts_for_capacity", select_and_record_clock)

    result = MemoryUpdater(config, storage, llm=None)._apply_updates(_memory(stored), update, agent_name="default", user_id="user-1")

    assert len(result["facts"]) == 10
    assert "User now prefers VS Code" in {fact["content"] for fact in result["facts"]}
    # Both passes score against one usage read and one clock.
    assert storage.usage_reads == 1
    assert len(clocks) == 2 and clocks[0] is not None and clocks[0] is clocks[1]


@pytest.mark.parametrize("hybrid_accepts", [False, True])
def test_correction_at_capacity_shadow_matches_a_hybrid_run(monkeypatch: pytest.MonkeyPatch, hybrid_accepts: bool) -> None:
    stored = [_stored_fact("fact_editor", "User prefers Vim")]
    stored += [_stored_fact(f"fact_note_{index}", f"User keeps durable note {index}") for index in range(8)]
    if hybrid_accepts:
        # Old facts score low under hybrid-v1, so it keeps the fresh replacement,
        # accepts the correction and refills the target's seat.
        stored.append({**_stored_fact("fact_zone", "User works in the UTC+9 time zone"), "confidence": 0.8})
        new_facts = [_fact("User now prefers VS Code"), _fact("User reads poetry", confidence=0.75)]
    else:
        # Recently confirmed facts outrank the fresh replacement, so hybrid-v1
        # rejects the correction, keeps Vim and evicts both new facts.
        confirmed_now = datetime.now(UTC).isoformat()
        stored.append(_stored_fact("fact_note_8", "User keeps durable note 8"))
        stored = [{**fact, "lastConfirmedAt": confirmed_now} for fact in stored]
        new_facts = [_fact("User now prefers VS Code", confidence=0.95), _fact("User reads poetry", confidence=0.8)]
    update = {
        "user": {},
        "history": {},
        "newFacts": new_facts,
        "factsToRemove": [
            {
                "id": "fact_editor",
                "scope": "user",
                "reason": "User changed their durable editor preference",
                "replacementFactIndex": 0,
            }
        ],
    }
    runs = []
    for config in ({"fact_eviction_shadow_enabled": True}, {"fact_eviction_policy": "hybrid-v1"}):
        # Give both runs the same new fact IDs.
        new_ids = itertools.count()
        monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(new_ids) << 96))
        decisions: list[tuple[FactEvictionDecision, FactEvictionDecision | None]] = []
        result = _updater(fact_confidence_threshold=0.7, max_facts=10, **config)._apply_updates(_memory(stored), copy.deepcopy(update), capacity_decisions=decisions)
        runs.append((result, decisions))
    [(_, [(decision, shadow)]), (hybrid_result, hybrid_decisions)] = runs

    assert ("User prefers Vim" in {fact["content"] for fact in hybrid_result["facts"]}) is not hybrid_accepts
    assert shadow is not None
    would_evict = {item.fact_id for item in shadow.evicted}
    assert would_evict == {item.fact_id for hybrid_decision, _ in hybrid_decisions for item in hybrid_decision.evicted}
    assert would_evict != {item.fact_id for item in decision.evicted}


def test_missing_classification_rejects_one_fact_without_aborting_other_updates() -> None:
    updater = _updater(fact_confidence_threshold=0.7, max_facts=100)
    current = _memory([_stored_fact("fact_old", "Old durable preference")])
    normalized = _normalize_memory_update_data(
        {
            "user": {},
            "history": {},
            "newFacts": [
                _fact("Accepted durable preference"),
                {"content": "Unclassified replacement", "category": "preference", "confidence": 0.9},
            ],
            "factsToRemove": [
                {
                    "id": "fact_old",
                    "scope": "user",
                    "reason": "Replace it",
                    "replacementFactIndex": 1,
                }
            ],
        }
    )

    result = updater._apply_updates(current, normalized)

    assert {fact["content"] for fact in result["facts"]} == {
        "Old durable preference",
        "Accepted durable preference",
    }


def test_legacy_string_removal_fails_closed_and_reports_missing_scope() -> None:
    updater = _updater()
    current = _memory([_stored_fact("fact_api", "User generally prefers API compatibility")])
    metrics: dict[str, object] = {}
    normalized = _normalize_memory_update_data(
        {
            "user": {},
            "history": {},
            "newFacts": [],
            "factsToRemove": ["fact_api"],
        }
    )

    result = updater._apply_updates(current, normalized, metrics=metrics)

    assert normalized["factsToRemove"] == [{"id": "fact_api"}]
    assert [fact["id"] for fact in result["facts"]] == ["fact_api"]
    assert metrics["scope_gate_rejections"]["removals"]["missing"] == 1


def test_signal_hints_require_cross_task_user_scope() -> None:
    updater = _updater()

    hints = updater._build_signal_hints(frozenset({"correction", "goal", "decision"}))

    assert "user-level" in hints
    assert "current task" in hints
    assert "thread" in hints


def test_prompt_requires_scope_labels_for_every_mutating_path() -> None:
    updater = _updater()
    message = MagicMock()
    message.type = "human"
    message.content = "Remember that I prefer concise answers."

    prepared = updater._prepare_update_prompt([message], agent_name="lead-agent", signals=frozenset())

    assert prepared is not None
    _, prompt = prepared
    prompt_text = "\n".join(_extract_text(getattr(item, "content", item)) for item in prompt)
    assert 'scope="user"' in prompt_text
    assert 'durability="durable"' in prompt_text
    assert 'authority="transactional"' in prompt_text
    assert '"scope": "user|thread|project", "authority": "descriptive|transactional"' in prompt_text
    assert "replacementFactIndex" in prompt_text
    assert "unrelated future thread" in prompt_text


def test_unclassified_consolidation_keeps_sources_and_reports_rejection() -> None:
    updater = _updater(
        consolidation_enabled=True,
        consolidation_min_facts=2,
        consolidation_max_groups_per_cycle=1,
        consolidation_max_sources=4,
    )
    current = _memory(
        [
            _stored_fact("fact_a", "User uses Python"),
            _stored_fact("fact_b", "User uses Rust"),
        ]
    )
    metrics: dict[str, object] = {}
    update = {
        "user": {},
        "history": {},
        "newFacts": [],
        "factsToRemove": [],
        "factsToConsolidate": [
            {
                "sourceIds": ["fact_a", "fact_b"],
                "consolidated": {
                    "content": "User uses Python and Rust",
                    "category": "preference",
                    "confidence": 0.9,
                },
            }
        ],
    }

    result = updater._apply_updates(current, update, metrics=metrics)

    assert {fact["id"] for fact in result["facts"]} == {"fact_a", "fact_b"}
    assert metrics["scope_gate_rejections"]["consolidations"]["missing"] == 1


def test_default_observability_warns_when_fact_scope_gate_rejects_most_items(caplog) -> None:
    payload = {
        "thread_id": "thread-scope",
        "model_name": "test-model",
        "success": True,
        "facts_extracted": 2,
        "facts_passed_confidence": 2,
        "rejected_low_confidence": 0,
        "rejected_by_scope_gate": 2,
        "scope_gate_rejections": {
            "facts": {"missing": 2, "scope": 0, "durability": 0, "authority": 0},
            "summaries": {"missing": 0, "scope": 0, "authority": 0},
            "removals": {"missing": 0, "scope": 0, "replacement": 0},
            "consolidations": {"missing": 0, "scope": 0, "durability": 0, "authority": 0},
        },
    }

    with caplog.at_level(logging.WARNING):
        _host_default_extraction_callback(payload)

    assert "scope-gate rejection rate 100% exceeds 60%" in caplog.text
