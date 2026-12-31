"""Effective versions of explicitly maintained project rules."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TypedDict

from deerflow.utils.time import coerce_iso

RULE_VERSIONS = "rule_versions"
RULE_PROPOSALS = "rule_proposals"
DISMISSED_RULE_PROPOSALS = "dismissed_rule_proposals"
MATCHED_RULE_IDS = "matched_project_rule_ids"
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


def ordinary_project_facts(facts: list[dict], versions: dict) -> list[dict]:
    """Exclude retained IDs and ordinary copies protected by the same source checks."""
    if not versions:
        return facts
    retained_texts = {version["content"].casefold() for version in versions.values()}
    return [fact for fact in facts if fact["id"] not in versions and fact["content"].casefold() not in retained_texts]


def thread_version(incarnation: str | None, created_at: datetime | str | None) -> str:
    return incarnation or coerce_iso(created_at)


def _rule_chains(versions: dict) -> tuple[dict[str, str], int]:
    """Identify aliases before choosing seeds, without changing their lexical scores."""
    successors = {key: (version.get("retirement") or {}).get("successor_id") for key, version in versions.items()}
    roots = {}
    longest = 1
    for root in versions.keys() - set(successors.values()):
        key = root
        length = 0
        while key in versions and key not in roots:
            roots[key] = root
            length += 1
            key = successors[key]
        longest = max(longest, length)
    return roots, longest


def rule_candidates(memory: dict, query: str | list[str]) -> tuple[list[str], date | None]:
    """Search the original rule texts, including the terms used before retirement."""
    from deerflow.agents.memory.backends.deermem.deermem.core.retrieval import FTS5Retrieval

    parts = [query] if isinstance(query, str) else query
    dates = set()
    for part in parts:
        # A clarification may explicitly revise the requested date.
        if matches := _AS_OF.findall(part):
            dates = {english or chinese for english, chinese in matches}
    today = datetime.now(UTC).date()
    try:
        as_of = today if not dates else None
        if len(dates) == 1:
            as_of = date.fromisoformat(next(iter(dates)))
    except ValueError:
        as_of = None

    versions = memory[RULE_VERSIONS]
    facts = {fact["id"]: fact["content"] for fact in memory["facts"] if fact.get("id")}
    facts.update({key: fact["content"] for key, fact in versions.items()})
    query = "\n".join(_AS_OF.sub("", part) for part in parts)
    # A transient, project-local index. Equal timestamps keep version selection
    # out of lexical ranking. Resolution below uses only confirmed transitions.
    created = datetime.now(UTC).isoformat()
    index = FTS5Retrieval()
    try:
        index.rebuild_from_facts([{"id": key, "content": text, "createdAt": created} for key, text in facts.items()])
        roots, longest = _rule_chains(versions)
        # Even if the longest chain fills the first ranks, one more hit
        # reaches the next distinct rule. Keep the best original evidence path.
        first_hits = {}
        for hit in index.search(query, top_k=longest + 1):
            seed = hit["id"]
            first_hits.setdefault(roots.get(seed, seed), seed)
            if len(first_hits) == 2:
                break
        return list(first_hits.values()), as_of
    finally:
        index.close()


@dataclass(frozen=True)
class RuleResolution:
    status: str
    version_id: str
    path: tuple[str, ...]
    evidence: tuple[RuleEvidence, ...]


def _transition_evidence(retirement: dict, successor: dict | None) -> tuple[RuleEvidence, ...]:
    """Following a successor attached after a withdrawal requires both decisions."""
    decision = retirement["evidence"]
    introduction = successor.get("introduction") if successor is not None else None
    if introduction is None or introduction == decision:
        return (decision,)
    return decision, introduction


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
        evidence.extend(_transition_evidence(versions[parent]["retirement"], versions[current]))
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
        successor_id = retired.get("successor_id")
        successor = versions.get(successor_id)
        if successor_id is None or (successor is not None and successor["starts_on"] > day):
            evidence.append(retired["evidence"])
            path[:0] = backward_path
            return result("withdrawn")
        evidence.extend(_transition_evidence(retired, successor))
        current = successor_id

    return result("unavailable")
