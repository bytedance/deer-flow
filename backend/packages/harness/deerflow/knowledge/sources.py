"""Shared validation, evidence-preserving budgets, and delegation forwarding."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Annotated, Any

from pydantic import BaseModel, Field, ValidationError

from .contract import KnowledgeSource, RetrievalResult

ARTIFACT_VERSION = 1
TRUNCATION_MARKER = "… (response truncated)"
_RESULT_LAYOUT_KEY = "knowledge_result_layout"
_SOURCE_ARTIFACT_KEYS = frozenset({"knowledge_sources", "knowledge_sources_version", "retrieval_sources", _RESULT_LAYOUT_KEY})
_ResultPosition = Annotated[int, Field(strict=True, ge=1, le=100)]
_CITATION_PATTERN = re.compile(r"\[citation:((?:\\.|[^\]\\])*)\]\(#knowledge-source-([a-f0-9]{32})\)")


class _ResultEntry(BaseModel):
    position: _ResultPosition
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, gt=0)
    source_id: str | None = None
    depends_on: list[_ResultPosition] = Field(max_length=99)


class _ResultLayout(BaseModel):
    digest: str
    entries: list[_ResultEntry] = Field(max_length=100)
    truncated: bool = Field(default=False, strict=True)
    # An empty notice denotes a saved file whose path did not fit the budget.
    file_notice: str | None = None


_ResultCandidate = tuple[_ResultEntry, str, KnowledgeSource | None]


def redact_strings(value: Any, secret: str | None) -> Any:
    """Redact before normalization so text and artifact never expose secrets."""
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]") if secret else value
    if isinstance(value, Mapping):
        return {key: redact_strings(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_strings(item, secret) for item in value]
    return value


def strip_source_artifact(artifact: Any) -> Any:
    """Remove only server-owned evidence keys from untrusted writes."""
    if isinstance(artifact, Mapping) and not _SOURCE_ARTIFACT_KEYS.isdisjoint(artifact):
        return {key: value for key, value in artifact.items() if key not in _SOURCE_ARTIFACT_KEYS}
    return artifact


def _prune_citations(content: str, allowed: set[str]) -> str:
    return _CITATION_PATTERN.sub(lambda match: match[0] if match[2] in allowed else match[1], content)


def _source_prefixes(artifact: Mapping) -> dict[str, set[str]]:
    """Dependent hits insert an evidence line between the citation and excerpt."""
    prefixes: dict[str, set[str]] = {}
    if has_result_layout(artifact):
        try:
            layout = _ResultLayout.model_validate(artifact[_RESULT_LAYOUT_KEY])
        except ValidationError:
            return prefixes
        for entry in layout.entries:
            if entry.source_id and entry.depends_on:
                prefixes.setdefault(entry.source_id, {""}).add(_evidence_line(entry.depends_on))
    return prefixes


def _rewrite_text_outside_entries(
    text: str,
    entry_rules: list[tuple[str, str]],
    transform_outside: Callable[[str], str],
) -> str:
    if not entry_rules:
        return transform_outside(text)
    out: list[str] = []
    pos = 0
    limit = len(text)
    while pos < limit:
        best_idx = -1
        best_rule: tuple[str, str] | None = None
        for old_entry, new_entry in entry_rules:
            if not old_entry:
                continue
            idx = text.find(old_entry, pos)
            if idx != -1 and (best_rule is None or idx < best_idx or (idx == best_idx and len(old_entry) > len(best_rule[0]))):
                best_idx = idx
                best_rule = (old_entry, new_entry)
        if best_rule is None:
            out.append(transform_outside(text[pos:]))
            break
        if best_idx > pos:
            out.append(transform_outside(text[pos:best_idx]))
        out.append(best_rule[1])
        pos = best_idx + len(best_rule[0])
    return "".join(out)


def prune_sources(content: str, artifact: Any) -> tuple[str, Any]:
    """Budget transformations retain only evidence still visible to the model."""
    if not isinstance(artifact, Mapping) or artifact.get("knowledge_sources_version") != ARTIFACT_VERSION:
        return content, artifact
    sources = sources_from_messages([{"type": "tool", "content": content, "artifact": artifact}])
    allowed = {source.id for source in sources}
    prefixes = _source_prefixes(artifact)
    entries = [f"{citation(source)}\n{prefix}{source.excerpt}" for source in sources for prefix in prefixes.get(source.id, {""})]
    content = _rewrite_text_outside_entries(
        content,
        [(entry, entry) for entry in entries],
        lambda segment: _prune_citations(segment, allowed),
    )
    if "retrieval_sources" in artifact:
        return content, {**artifact, "retrieval_sources": [source.model_dump(mode="json", exclude_none=True) for source in sources]}
    return content, {**artifact, **source_artifact(sources)}


def truncate(value: str, max_chars: int, *, marker: str = "…") -> str:
    max_chars = max(0, max_chars)
    if len(value) <= max_chars:
        return value
    if max_chars <= len(marker):
        return marker[:max_chars]
    return f"{value[: max_chars - len(marker)].rstrip()}{marker}"


def source_artifact(sources: Iterable[KnowledgeSource]) -> dict[str, Any]:
    return {"knowledge_sources_version": ARTIFACT_VERSION, "knowledge_sources": [source.model_dump(mode="json", exclude_none=True) for source in sources]}


def _rewrite_transformed_text(content: object, apply_replacements: Callable[[str], str]) -> object:
    if isinstance(content, str):
        return apply_replacements(content)
    if isinstance(content, list):
        rebuilt: list[object] = []
        for block in content:
            if isinstance(block, str):
                rebuilt.append(apply_replacements(block))
            elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                rebuilt.append({**block, "text": apply_replacements(block["text"])})
            else:
                rebuilt.append(block)
        return rebuilt
    return content


def _refresh_result_layout(
    artifact: dict[str, Any],
    original: str,
    content: str,
    rewrite: Callable[[str], str],
    source_ids: dict[str, str | None],
) -> None:
    """Remap validated entry spans only when they reproduce the rewritten message."""
    try:
        layout = _ResultLayout.model_validate(artifact[_RESULT_LAYOUT_KEY])
    except ValidationError:
        return
    if layout.digest != _content_digest(original):
        return
    previous = offset = 0
    entries = []
    for entry in layout.entries:
        if not previous <= entry.start < entry.end <= len(original):
            return
        gap = original[previous : entry.start]
        text = rewrite(original[entry.start : entry.end])
        if not content.startswith(gap + text, offset):
            return
        start = offset + len(gap)
        offset = start + len(text)
        source_id = source_ids.get(entry.source_id, entry.source_id) if entry.source_id else None
        entries.append(entry.model_dump() | {"start": start, "end": offset, "source_id": source_id})
        previous = entry.end
    notice = rewrite(layout.file_notice) if layout.file_notice else layout.file_notice
    _set_result_layout(artifact, content, entries, truncated=layout.truncated, file_notice=notice, preserve=True)


def _transform_legacy_sources(artifact: Mapping, transform: Callable[[str], str]) -> Mapping:
    legacy = artifact.get("knowledge_sources")
    if isinstance(legacy, Mapping) and legacy.get("version") == 1 and isinstance(legacy.get("sources"), list):
        new_legacy_sources: list[Any] = []
        changed = False
        for item in legacy["sources"]:
            if not isinstance(item, Mapping):
                new_legacy_sources.append(item)
                continue
            updated_item = dict(item)
            for field in ("dataset_name", "document_name", "text"):
                val = item.get(field)
                if isinstance(val, str):
                    new_val = transform(val)
                    if new_val != val:
                        updated_item[field] = new_val
                        changed = True
            new_legacy_sources.append(updated_item)
        if not changed:
            return artifact
        return {**artifact, "knowledge_sources": {**legacy, "sources": new_legacy_sources}}

    return artifact


def transform_source_artifact(
    content: object,
    artifact: Any,
    transform: Callable[[str], str],
    *,
    original_content: object = None,
) -> tuple[object, Any, bool]:
    """Align structured sources with already transformed content and its original layout."""
    if not isinstance(artifact, Mapping):
        return content, artifact, False

    # Mixed results carry native RAGFlow snapshots alongside retrieval_sources.
    original_artifact = artifact
    artifact = _transform_legacy_sources(artifact, transform)
    legacy_changed = artifact is not original_artifact
    if type(artifact.get("knowledge_sources_version")) is int and artifact.get("knowledge_sources_version") == ARTIFACT_VERSION:
        key = "knowledge_sources" if isinstance(artifact.get("knowledge_sources"), list) else "retrieval_sources" if isinstance(artifact.get("retrieval_sources"), list) else None
        if key is None:
            return content, artifact, legacy_changed
        raw_sources = artifact[key]
        prefixes = _source_prefixes(artifact)
        new_sources: list[Any] = []
        entry_rules: list[tuple[str, str]] = []
        fallback_replacements: list[tuple[str, str]] = []
        source_ids: dict[str, str | None] = {}
        changed = False
        for raw in raw_sources:
            try:
                old_source = KnowledgeSource.model_validate(raw)
            except (ValidationError, TypeError):
                changed = True
                continue
            if not isinstance(raw, Mapping) or raw.get("id") != old_source.id:
                changed = True
                continue
            raw_transformed_excerpt = transform(old_source.excerpt)
            new_title = truncate(transform(old_source.title), 500)
            new_excerpt = truncate(raw_transformed_excerpt, 100_000)
            new_dataset = truncate(transform(old_source.dataset_name), 500).strip() or None if old_source.dataset_name is not None else None
            # A rewritten URL could still be valid but point to another record.
            new_url = old_source.url
            if new_url is not None and transform(str(new_url)) != str(new_url):
                new_url = None
            if (new_title, new_excerpt, new_dataset, new_url) != (old_source.title, old_source.excerpt, old_source.dataset_name, old_source.url):
                candidate = {
                    **old_source.model_dump(exclude={"id"}),
                    "title": new_title,
                    "excerpt": new_excerpt,
                    "dataset_name": new_dataset,
                    "url": new_url,
                }
                old_cit = transform(citation(old_source))
                try:
                    new_source = KnowledgeSource.model_validate(candidate)
                except (ValidationError, TypeError):
                    # A blank title or excerpt can no longer support a citation.
                    source_ids[old_source.id] = None
                    if old_source.id in old_cit:
                        fallback_replacements.append((old_cit, "Unattributed content"))
                    changed = True
                    continue
                new_sources.append(new_source.model_dump(mode="json", exclude_none=True))
                source_ids[old_source.id] = new_source.id
                new_cit = citation(new_source)
                for prefix in prefixes.get(old_source.id, {""}):
                    new_entry = f"{new_cit}\n{prefix}{new_source.excerpt}"
                    entry_rules.append((f"{old_cit}\n{prefix}{raw_transformed_excerpt}", new_entry))
                    if raw_transformed_excerpt != new_source.excerpt:
                        entry_rules.append((f"{old_cit}\n{prefix}{new_source.excerpt}", new_entry))
                if old_source.id in old_cit:
                    fallback_replacements.append((old_cit, new_cit))
                fallback_replacements.append((f"#knowledge-source-{old_source.id}", f"#knowledge-source-{new_source.id}"))
                changed = True
            else:
                new_sources.append(raw)
                for prefix in prefixes.get(old_source.id, {""}):
                    entry_text = f"{citation(old_source)}\n{prefix}{old_source.excerpt}"
                    entry_rules.append((entry_text, entry_text))
        update_layout = has_result_layout(artifact) and isinstance(original_content, str) and (changed or original_content != content)
        if not changed and not update_layout:
            return content, artifact, legacy_changed

        def replace_outside_evidence(segment: str) -> str:
            for old, new in fallback_replacements:
                segment = segment.replace(old, new)
            return segment

        def rewrite(text: str) -> str:
            return _rewrite_text_outside_entries(text, entry_rules, replace_outside_evidence)

        updated = {**artifact, key: new_sources}
        content = _rewrite_transformed_text(content, rewrite)
        if update_layout and isinstance(original_content, str) and isinstance(content, str):
            _refresh_result_layout(updated, original_content, content, lambda text: rewrite(transform(text)), source_ids)
        return content, updated, True

    return content, artifact, legacy_changed


def citation(source: KnowledgeSource) -> str:
    # Escape labels before inserting provider-controlled titles into markdown.
    title = source.title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]").replace("\n", " ")
    return f"[citation:{title}](#knowledge-source-{source.id})"


def _evidence_line(positions: list[int]) -> str:
    if not positions:
        return ""
    references = ", ".join(f"result [{position}]" for position in positions)
    return f"Evidence: {references}.\n"


def _content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8", errors="surrogatepass")).hexdigest()


def has_result_layout(artifact: Any) -> bool:
    """Check whether projection must handle the result's entry layout."""
    return isinstance(artifact, Mapping) and _RESULT_LAYOUT_KEY in artifact


def _set_result_layout(artifact: dict[str, Any], content: str, entries: list[dict[str, Any]], *, truncated: bool, file_notice: str | None = None, preserve: bool = False) -> None:
    if preserve or file_notice is not None or any(entry["depends_on"] for entry in entries):
        layout: dict[str, Any] = {"digest": _content_digest(content), "entries": entries}
        if truncated:
            layout["truncated"] = True
        if file_notice is not None:
            layout["file_notice"] = file_notice
        artifact[_RESULT_LAYOUT_KEY] = layout


def format_result(result: RetrievalResult, *, max_chars_per_chunk: int = 800, max_total_chars: int = 8000) -> tuple[str, dict[str, Any]]:
    """Budget text and its evidence together; never cut a citation in half."""
    entries: list[str] = []
    layout: list[dict[str, Any]] = []
    sources: list[KnowledgeSource] = []
    retained_evidence: set[int] = set()
    used_chars = 0
    budget = max(0, max_total_chars)
    truncated = False
    for index, hit in enumerate(result.hits, 1):
        if index > 100:
            truncated = True
            break  # Match the bounded artifact readers and delegation ledger.
        if not retained_evidence.issuperset(hit.depends_on):
            truncated = True
            continue
        evidence_line = _evidence_line(hit.depends_on)
        raw_content = hit.content.strip()
        content = truncate(raw_content, max_chars_per_chunk - len(evidence_line))
        if not content or (evidence_line and content == "…"):
            truncated |= bool(evidence_line)
            continue
        source = hit.source
        # Evidence must be from this hit. Adapters cannot attach unrelated text.
        if source is not None and source.excerpt != raw_content:
            source = None
        if content == "…" and len(raw_content) > len(content):
            source = None  # A truncation marker alone is not retrieved evidence.
        if source is not None:
            source = KnowledgeSource.model_validate({**source.model_dump(exclude={"id"}), "excerpt": content})
        header = f"[{index}] {citation(source) if source else 'Unattributed content'}\n"
        separator = "\n\n" if entries else ""
        remaining = budget - used_chars - len(separator)
        entry = header + evidence_line + content
        if len(entry) > remaining:
            # Skip this hit without changing its excerpt or source identity;
            # a later, shorter entry may still fit the remaining budget.
            truncated = True
            continue
        entries.append(separator + entry)
        layout.append({"position": index, "start": used_chars + len(separator), "end": used_chars + len(separator) + len(entry), "source_id": source.id if source is not None else None, "depends_on": hit.depends_on.copy()})
        used_chars += len(separator) + len(entry)
        if source is not None:
            sources.append(source)
            retained_evidence.add(index)
    text = "".join(entries)
    if truncated:
        remaining = budget - len(text)
        text += truncate(TRUNCATION_MARKER, remaining, marker="")
    elif not text:
        text = truncate("No relevant content found.", budget, marker="")
    artifact = source_artifact(sources)
    _set_result_layout(artifact, text, layout, truncated=truncated)
    return text, artifact


def _project_result_entries(candidates: list[_ResultCandidate]) -> tuple[str, list[dict[str, Any]], dict[str, KnowledgeSource]]:
    """Reconcile one proposed selection without mutating its original excerpts."""
    source_ids = {entry.position: source.id for entry, _, source in candidates if source is not None}
    allowed = set(source_ids.values())
    while True:
        cleaned = []
        unchanged_ids: set[str] = set()
        evidence: set[int] = set()
        for entry, body, source in candidates:
            if not evidence.issuperset(entry.depends_on):
                continue
            body = _prune_citations(body, allowed).strip()
            if not body:
                continue
            if source is not None:
                evidence.add(entry.position)
                if source.excerpt == body:
                    unchanged_ids.add(source_ids[entry.position])
            cleaned.append((entry, body, source))
        stable = unchanged_ids == allowed and cleaned == candidates
        candidates = cleaned
        if stable:
            break
        # Changed excerpts cannot support their original citation handles.
        # Only remove handles/entries here; rebuild source IDs once at the end.
        allowed = unchanged_ids

    entries, layout = [], []
    retained_sources: dict[str, KnowledgeSource] = {}
    used = 0
    for entry, body, source in candidates:
        if source is not None:
            if source.excerpt != body:
                source = KnowledgeSource.model_validate({**source.model_dump(exclude={"id"}), "excerpt": body})
            retained_sources[source.id] = source
        text = f"[{entry.position}] {citation(source) if source else 'Unattributed content'}\n{_evidence_line(entry.depends_on)}{body}"
        start = used + (2 if entries else 0)
        used = start + len(text)
        entries.append(text)
        layout.append(entry.model_dump() | {"start": start, "end": used, "source_id": source.id if source else None})
    return "\n\n".join(entries), layout, retained_sources


def _result_trial(candidate: _ResultCandidate, selected: list[_ResultCandidate], by_position: dict[int, _ResultCandidate], by_source: dict[str, _ResultCandidate]) -> list[_ResultCandidate]:
    trial = {item[0].position: item for item in selected}
    required = [candidate]
    visited: set[int] = set()
    while required:
        item = required.pop()
        if item[0].position in visited:
            continue
        visited.add(item[0].position)
        trial[item[0].position] = item
        required.extend(by_position[position] for position in item[0].depends_on if position in by_position)
        if by_source:
            required.extend(by_source[match[2]] for match in _CITATION_PATTERN.finditer(item[1]) if match[2] in by_source)
    return sorted(trial.values(), key=lambda item: item[0].position)


def budget_dependent_result(content: str, artifact: Any, max_chars: int, *, file_notice: str = "", max_total_chars: int | None = None) -> tuple[str, dict[str, Any]] | None:
    """Project whole retrieval entries and their evidence into a later budget."""
    if not has_result_layout(artifact):
        return None
    updated = {key: value for key, value in artifact.items() if key != _RESULT_LAYOUT_KEY}
    try:
        layout = _ResultLayout.model_validate(artifact[_RESULT_LAYOUT_KEY])
    except ValidationError:
        layout = None
    if layout is not None and layout.digest != _content_digest(content):
        layout = None
    tail = content[layout.entries[-1].end if layout.entries else 0 :] if layout is not None else ""
    if not file_notice and layout is not None:
        if layout.file_notice and tail.endswith(layout.file_notice):
            file_notice = layout.file_notice
        elif layout.file_notice is None:
            # Older previews kept the generated notice after the last entry span.
            _, prefix, notice = tail.partition("[Full output saved to /mnt/user-data/outputs/")
            if prefix and notice.endswith(". Use read_file to inspect it.]"):
                file_notice = prefix + notice
    # Legacy layouts lack the omission flag. Only inspect the generated tail,
    # where an older projection may have had room for just part of the marker.
    legacy_marker = tail.removesuffix(file_notice).strip()
    had_marker = bool(legacy_marker) and TRUNCATION_MARKER.startswith(legacy_marker)
    file_backed = bool(file_notice) or (layout is not None and layout.file_notice is not None)
    total_chars = max_chars if max_total_chars is None else max_total_chars
    omitted_notice = file_backed and (not file_notice or len(file_notice) > total_chars)
    if omitted_notice:
        file_notice = ""
    notice_cost = len(file_notice) + 2 if file_notice else 0
    max_chars = min(max_chars, max(0, total_chars - notice_cost))
    candidates: list[_ResultCandidate] = []
    previous_position = previous_end = 0
    if layout is not None:
        available = {source.id: source for source in sources_from_messages([{"type": "tool", "content": content, "artifact": artifact}])}
        for entry in layout.entries:
            if not (entry.position > previous_position and previous_end <= entry.start < entry.end <= len(content)):
                continue
            previous_position, previous_end = entry.position, entry.end
            text = content[entry.start : entry.end]
            source = available.get(entry.source_id) if entry.source_id is not None else None
            if entry.source_id is not None and source is None:
                continue
            label = citation(source) if source is not None else "Unattributed content"
            prefix = f"[{entry.position}] {label}\n" + _evidence_line(entry.depends_on)
            if not text.startswith(prefix) or (source is not None and text[len(prefix) :] != source.excerpt):
                continue
            body = text[len(prefix) :]
            minimum = body
            while (pruned := _prune_citations(minimum, set()).strip()) != minimum:
                minimum = pruned
            # Even removing every destination cannot make this entry fit.
            if len(prefix) >= max_chars or len(prefix) + len(minimum) > max_chars:
                continue
            candidates.append((entry, body, source))

    selected: list[_ResultCandidate] = []
    positions: set[int] = set()
    by_position = {item[0].position: item for item in candidates}
    by_source = {item[2].id: item for item in candidates if item[2] is not None}
    # Admit the complete valid group when it fits, including entries whose
    # inline citations and explicit dependencies need each other to survive.
    text, retained_layout, retained_sources = _project_result_entries(candidates)
    if len(text) <= max_chars:
        candidates = []
    else:
        text, retained_layout, retained_sources = "", [], {}
    while candidates:
        pending = []
        for candidate in candidates:
            entry = candidate[0]
            if entry.position in positions:
                continue
            # Usually declared dependencies suffice. An otherwise empty entry
            # may also need its inline citation's evidence admitted with it.
            for support in ({}, by_source):
                trial = _result_trial(candidate, selected, by_position, support)
                projected, projected_layout, projected_sources = _project_result_entries(trial)
                projected_positions = {item["position"] for item in projected_layout}
                if entry.position in projected_positions:
                    if positions.issubset(projected_positions) and len(projected) <= max_chars:
                        selected = [item for item in trial if item[0].position in projected_positions]
                        positions = projected_positions
                        text, retained_layout, retained_sources = projected, projected_layout, projected_sources
                    break  # Restoring more links cannot rescue an oversized group.
            if entry.position not in positions:
                pending.append(candidate)
        if len(pending) == len(candidates):
            break
        # Accepted positions only grow (at most 100). Retry earlier empty or
        # dependent entries after later evidence makes their citations valid.
        # Every trial starts from original bodies: restored links and changed
        # source IDs must fit too, not just the newly admitted entry's text.
        candidates = pending

    separator = "\n\n" if text else ""
    truncated = omitted_notice or layout is None or layout.truncated or len(retained_layout) < len(layout.entries) or had_marker
    if truncated:
        remaining = max_chars - len(text) - len(separator)
        if remaining > 0:
            text += separator + TRUNCATION_MARKER[:remaining]
    if file_notice:
        text = f"{text}\n\n{file_notice}" if text else file_notice
    updated.update(source_artifact(retained_sources.values()))
    _set_result_layout(updated, text, retained_layout, truncated=truncated, file_notice=file_notice if file_backed else None, preserve=layout is not None)
    return text, updated


def sources_from_messages(messages: Iterable[Any]) -> list[KnowledgeSource]:
    """Accept native and serialized ToolMessages, never assistant claims.

    Child values accumulation scans changed message suffixes and retains bounded
    evidence across compaction. Replay deduplicates by evidence identity.
    """
    sources: dict[str, KnowledgeSource] = {}
    for message in messages:
        if isinstance(message, Mapping):
            kind, artifact, content = message.get("type"), message.get("artifact"), message.get("content")
        else:
            kind, artifact, content = getattr(message, "type", None), getattr(message, "artifact", None), getattr(message, "content", None)
        if kind != "tool" or not isinstance(content, str) or not isinstance(artifact, Mapping) or type(artifact.get("knowledge_sources_version")) is not int or artifact.get("knowledge_sources_version") != ARTIFACT_VERSION:
            continue
        raw_sources = artifact.get("knowledge_sources") if isinstance(artifact.get("knowledge_sources"), list) else artifact.get("retrieval_sources")
        if not isinstance(raw_sources, list):
            continue
        for raw in raw_sources[:100]:
            try:
                source = KnowledgeSource.model_validate(raw)
            except (ValidationError, TypeError):
                continue
            if not isinstance(raw, Mapping) or raw.get("id") != source.id:
                continue
            if source.excerpt in content and f"#knowledge-source-{source.id}" in content:
                sources[source.id] = source
    return list(sources.values())[-100:]


def forward_sources(report: str, raw_sources: Iterable[Any], *, max_total_chars: int = 8000) -> tuple[str, dict[str, Any]]:
    """Forward only citations backed by child tool evidence, with excerpts."""
    hits = []
    from .contract import RetrievalHit

    for raw in raw_sources:
        try:
            source = KnowledgeSource.model_validate(raw)
        except (ValidationError, TypeError):
            continue
        if isinstance(raw, Mapping) and raw.get("id") == source.id and f"#knowledge-source-{source.id}" in report:
            hits.append(RetrievalHit(content=source.excerpt, source=source))
    if not hits:
        return prune_sources(report, source_artifact([]))
    evidence, artifact = format_result(RetrievalResult(hits=hits), max_chars_per_chunk=100_000, max_total_chars=max_total_chars)
    return prune_sources(f"{report}\n\nKnowledge evidence:\n{evidence}", artifact)
