"""Effective versions of explicitly maintained project rules."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TypedDict

from deerflow.utils.time import coerce_iso

RULE_VERSIONS = "rule_versions"
_AS_OF = re.compile(
    r"(?:\bas of\s+|截至\s*)(\d{4}-\d{2}-\d{2})(?![\d-])"
    r"|(?<![\d-])(\d{4}-\d{2}-\d{2})\s*(?:当时|那天|当天|生效的那版)",
    re.IGNORECASE,
)


class RuleEvidence(TypedDict):
    thread_id: str
    thread_version: str
    message_seq: int
    offset: int
    length: int
    digest: str


def thread_version(incarnation: str | None, created_at: datetime | str | None) -> str:
    return incarnation or coerce_iso(created_at)


def rule_candidates(memory: dict, query: str) -> tuple[list[str], date | None]:
    """Search the original rule texts, including the terms used before retirement."""
    from deerflow.agents.memory.backends.deermem.deermem.core.retrieval import FTS5Retrieval

    dates = {english or chinese for english, chinese in _AS_OF.findall(query)}
    today = datetime.now(UTC).date()
    try:
        as_of = today if not dates else None
        if len(dates) == 1:
            as_of = date.fromisoformat(next(iter(dates)))
    except ValueError:
        as_of = None

    facts = {fact["id"]: fact["content"] for fact in memory["facts"] if fact.get("id")}
    facts.update({key: fact["content"] for key, fact in memory[RULE_VERSIONS].items()})
    query = _AS_OF.sub("", query)
    # A transient, project-local index. Equal timestamps keep version selection
    # out of lexical ranking. Resolution below uses only confirmed transitions.
    created = datetime.now(UTC).isoformat()
    index = FTS5Retrieval()
    try:
        index.rebuild_from_facts([{"id": key, "content": text, "createdAt": created} for key, text in facts.items()])
        return [hit["id"] for hit in index.search(query, top_k=2)], as_of
    finally:
        index.close()


@dataclass(frozen=True)
class RuleResolution:
    status: str
    version_id: str
    path: tuple[str, ...]
    evidence: tuple[RuleEvidence, ...]


def resolve_version(versions: dict, seed: str, as_of: date | None) -> RuleResolution:
    """Resolve the matching rule through time, stopping at gaps or broken links."""
    current = seed
    path: list[str] = []
    evidence: list[RuleEvidence] = []

    def result(status: str) -> RuleResolution:
        return RuleResolution(status, current, tuple(path), tuple(evidence))

    if as_of is None:
        return result("unavailable")
    day = as_of.isoformat()

    # A query can match the wording of a newer version while asking about an
    # older date. Walk back to the last version that had started by that date.
    while current in versions and (versions[current].get("starts_on") or "") > day:
        parents = [key for key, version in versions.items() if (version.get("retirement") or {}).get("successor_id") == current]
        if len(parents) != 1 or current in path:
            return result("unavailable")
        parent = parents[0]
        retirement_evidence = versions[parent]["retirement"]["evidence"]
        evidence.append(retirement_evidence)
        # Attaching a successor after a withdrawal records a separate decision.
        introduction = versions[current].get("introduction")
        if introduction is not None and introduction != retirement_evidence:
            evidence.append(introduction)
        path.append(current)
        current = parent

    # Restart the forward walk at the requested date. Keep the backwards path
    # as provenance, without using it for cycle detection in this walk.
    backward_path = tuple(path)
    path.clear()
    while current in versions and current not in path:
        path.append(current)
        retired = versions[current].get("retirement")
        if not retired or retired["on"] > day:
            path[:0] = backward_path
            return result("effective")
        evidence.append(retired["evidence"])
        successor = retired.get("successor_id")
        if successor is None:
            path[:0] = backward_path
            return result("withdrawn")
        if successor in versions and versions[successor]["starts_on"] > day:
            path[:0] = backward_path
            return result("withdrawn")
        current = successor

    return result("unavailable")
