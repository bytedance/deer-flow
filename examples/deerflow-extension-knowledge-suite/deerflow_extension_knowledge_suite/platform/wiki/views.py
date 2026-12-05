"""Published-reader projections derived only from admitted Wiki pages."""

import re
from collections import Counter, defaultdict

_PLAIN_REF = re.compile(r"!?\[([^\]\r\n]*)\](?:\([^\r\n]*?\)|\[[^\]\r\n]*\])")
_WIKI_REF = re.compile(r"\[\[([^\]\r\n]{1,768})\]\]")
_MARKDOWN_REFERENCE = re.compile(r"(?m)^\s{0,3}\[[^\]\r\n]+\]:[^\r\n]*")
_URL = re.compile(r"(?i)(?:[\w+.-]+://|/api/|/files(?:[/\?]|\b)|/r/|data:|javascript:)[^\s<>()\[\]]+")
_HTML = re.compile(r"(?s)<[^<>]*>")


def safe_markdown(value, *, visible=None):
    """Keep display text/formatting; strip destinations, attachments and raw HTML.

    The browser renders the resulting subset with text DOM nodes, never live
    HTML or automatic URL expansion. The raw text is not a proxy for files.
    """
    if not isinstance(value, str):
        return ""
    value = _MARKDOWN_REFERENCE.sub("", value)
    value = _WIKI_REF.sub(
        lambda match: match[0] if visible is None or match[1].split("|", 1)[0].strip() in visible else "",
        value,
    )
    value = _PLAIN_REF.sub(lambda match: "" if match[0].startswith("!") else match[1], value)
    value = _HTML.sub("", value)
    return _URL.sub("", value)


def page_display(page, *, visible=None):
    result = {key: value for key, value in page.items() if not key.startswith("_")}
    visible = None if visible is None else set(visible)
    if "content" in result:
        result["content"] = safe_markdown(result["content"], visible=visible)
    if "summary" in result:
        result["summary"] = safe_markdown(result["summary"], visible=visible)
    for field in ("in_links", "out_links"):
        if visible is not None:
            result[field] = [slug for slug in result.get(field, []) if slug in visible]
    return result


def edges_from(pages):
    for source, row in pages.items():
        for dest in row.get("out_links", ()):
            if dest in pages:
                yield source, dest


def published_graph(pages, query):
    mode = query.get("mode", "overview")
    center, depth, limit = query.get("center"), query.get("depth", 1), query.get("limit", 50)
    kinds = query.get("types", "")
    wanted = set(kinds.split(",")) if kinds else None
    selected = {slug: row for slug, row in pages.items() if wanted is None or row["page_type"] in wanted or slug == center}
    edges = list(edges_from(selected))
    adjacent = defaultdict(set)
    for source, target in edges:
        adjacent[source].add(target)
        adjacent[target].add(source)
    if mode == "ego":
        if center not in selected:
            raise FileNotFoundError("Wiki page not available")
        ordered, seen, ring = [center], {center}, [center]
        for _ in range(depth):
            ring = sorted({next_slug for slug in ring for next_slug in adjacent[slug] if next_slug not in seen})
            seen.update(ring)
            ordered.extend(ring)
    else:
        degrees = Counter(endpoint for edge in edges for endpoint in edge)
        ordered = sorted(selected, key=lambda slug: (-degrees[slug], selected[slug]["title"].casefold(), slug))
    visible = set(ordered[:limit])
    actual = [(source, target) for source, target in edges if source in visible and target in visible]
    degrees = Counter(endpoint for edge in actual for endpoint in edge)
    nodes = [{key: selected[slug][key] for key in ("slug", "title", "page_type")} | {"link_count": degrees[slug]} for slug in ordered[:limit]]
    meta = {"mode": mode, "total": len(ordered), "returned": len(nodes), "truncated": len(nodes) < len(ordered)}
    if mode == "ego":
        meta.update(center=center, depth=depth)
    return {"nodes": nodes, "edges": [{"source": source, "target": target} for source, target in actual], "meta": meta}


def published_stats(pages):
    edges = list(edges_from(pages))
    targets = {dest for _, dest in edges}
    recent = sorted(pages.values(), key=lambda page: (page.get("updated_at", ""), page["slug"]), reverse=True)
    return {
        "total_pages": len(pages),
        "pages_by_type": dict(Counter(page["page_type"] for page in pages.values())),
        "total_links": len(edges),
        "orphan_count": sum(slug not in targets for slug in pages),
        "recent_updates": [page_display(page, visible=pages) for page in recent[:10]],
    }


def published_index(pages, query):
    groups = defaultdict(list)
    kinds = set(query["types"].split(",")) if query.get("types") else None
    visible = set(pages)
    for row in pages.values():
        if row["page_type"] != "index" if kinds is None else row["page_type"] in kinds:
            entry = {key: row[key] for key in ("slug", "title", "folder_id", "category_path") if key in row}
            if "summary" in row:
                entry["summary"] = safe_markdown(row["summary"], visible=visible)
            groups[row["page_type"]].append(entry)
    response = []
    page_size = query.get("limit", 50)
    for kind, items in sorted(groups.items()):
        if query.get("cursor") and not query["cursor"].startswith(f"{kind}:"):
            continue
        items.sort(key=lambda row: (row["title"].casefold(), row["slug"]))
        offset = 0
        if query.get("cursor"):
            encoded = query["cursor"].removeprefix(f"{kind}:")
            if not encoded.isascii() or not encoded.isdecimal() or len(encoded) > 6:
                raise ValueError("Invalid Wiki index cursor")
            offset = int(encoded)
        result = {"type": kind, "total": len(items), "items": items[offset : offset + page_size]}
        if offset + page_size < len(items):
            result["next_cursor"] = f"{kind}:{offset + page_size}"
        response.append(result)
    return {"groups": response}
