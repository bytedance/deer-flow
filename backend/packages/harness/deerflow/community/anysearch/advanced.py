"""Optional, first-party-configured AnySearch discovery and batched search tools."""

import asyncio
import json

import httpx
from langchain.tools import tool
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from .tools import _AnySearchError, _format_error, _new_client, _request, _result_count, _safe_output, _search_results, _SearchArguments, _settings, _string

_MAX_BATCH_QUERIES = 5
_MAX_DISCOVERY_DOMAINS = 5


class _SearchItem(_SearchArguments):
    # Strict model APIs require nullable fields to be present in nested objects.
    # Schema metadata preserves defaults for programmatic batch callers.
    model_config = ConfigDict(strict=True, json_schema_extra={"required": list(_SearchArguments.model_fields)})

    query: str = Field(min_length=1, description="Search keywords describing the information to find.")


class _BatchSearchArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    queries: list[_SearchItem] = Field(min_length=1, max_length=_MAX_BATCH_QUERIES, description="Independent searches, returned in the original input order.")


class _BatchSearchTool(StructuredTool):
    @property
    def tool_call_schema(self) -> type[BaseModel]:
        # Advertise each item's fields without moving validation ahead of the
        # per-item error boundary and rejecting an otherwise useful batch.
        return _BatchSearchArguments


def _objects(rows: object, label: str) -> list[dict]:
    if not isinstance(rows, list):
        raise _format_error(label, rows)
    items = [row for row in rows if isinstance(row, dict)]
    if rows and not items:
        raise _format_error(f"{label} entry", rows[0])
    return items


async def _catalog(client: httpx.AsyncClient, key: str | None, client_name: str, domains: list[str] | None = None) -> list[dict]:
    if domains is None:
        data = await _request(client, "GET", "/v1/domains", key, client_name)
        return [{field: domain[field] for field in ("domain", "description", "sub_domain_count") if field in domain} for domain in _objects(data.get("domains"), "domains") if _string(domain.get("domain"))]

    if not 1 <= len(domains) <= _MAX_DISCOVERY_DOMAINS or any(not domain.strip() for domain in domains):
        raise _AnySearchError("Provide one to five non-empty AnySearch domain names")
    names = list(dict.fromkeys(domain.strip() for domain in domains))
    data = await _request(client, "GET", "/v1/sub-domains", key, client_name, params=[("domain", domain) for domain in names])
    catalog = []
    for domain in _objects(data.get("domains"), "domains"):
        if (name := _string(domain.get("domain"))) not in names:
            continue
        capabilities = []
        for capability in _objects(domain.get("sub_domains"), "sub_domains"):
            tag = _string(capability.get("sub_domain"))
            if not tag:
                continue
            raw_fields = capability.get("params", {})
            if not isinstance(raw_fields, dict):
                raise _format_error("params", raw_fields)
            fields = {}
            for field, definition in raw_fields.items():
                if not isinstance(definition, dict) or not isinstance(definition.get("required"), bool):
                    raise _format_error("parameter definition", definition)
                fields[field] = {
                    "required": definition["required"],
                    "description": _string(definition.get("description")),
                }
                if type(definition.get("sort_order")) is int:
                    fields[field]["sort_order"] = definition["sort_order"]
            capabilities.append({"sub_domain": tag, "description": _string(capability.get("description")), "params": fields})
        catalog.append({"domain": name, "description": _string(domain.get("description")), "sub_domains": capabilities})
    return catalog


def _domain_for_tag(tag: str) -> str:
    domain, dot, capability = tag.partition(".")
    if not dot or not domain or not capability or any(c.isspace() for c in tag):
        raise _AnySearchError("Use a complete AnySearch tag returned by capability discovery")
    return domain


async def _tag_parameters(
    client: httpx.AsyncClient,
    key: str | None,
    client_name: str,
    tag: str,
    params: dict[str, JsonValue],
    catalog_tasks: dict[str, asyncio.Task[list[dict]]] | None,
) -> dict[str, JsonValue]:
    domain = _domain_for_tag(tag)
    if catalog_tasks is None:
        catalog = await _catalog(client, key, client_name, [domain])
    else:
        # Batch items from the same domain share a single request. All catalog
        # tasks are awaited by their caller during the batch.
        if domain not in catalog_tasks:
            catalog_tasks[domain] = asyncio.create_task(_catalog(client, key, client_name, [domain]))
        catalog = await catalog_tasks[domain]
    fields = next((entry["params"] for group in catalog for entry in group["sub_domains"] if entry["sub_domain"] == tag), None)
    if fields is None:
        raise _AnySearchError("Unknown AnySearch tag; run capability discovery again")

    if unknown := sorted(params.keys() - fields.keys()):
        raise _AnySearchError(f"Unknown parameters for the AnySearch tag: {', '.join(unknown)}")
    if missing := [name for name, spec in fields.items() if spec["required"] and (name not in params or params[name] is None)]:
        raise _AnySearchError(f"Missing required AnySearch parameters: {', '.join(missing)}. Use an empty string only for a known inapplicable value.")
    return {name: value for name, value in params.items() if fields[name]["required"] or (value is not None and value != "")}


async def _search(
    client: httpx.AsyncClient,
    key: str | None,
    client_name: str,
    query: str,
    count: int,
    tag: str | None,
    params: dict[str, JsonValue] | None,
    *,
    catalog_tasks: dict[str, asyncio.Task[list[dict]]] | None = None,
) -> list[dict[str, str]]:
    if not query.strip():
        raise _AnySearchError("AnySearch needs a non-empty query")
    payload: dict[str, object] = {"query": query, "max_results": count}
    if tag is not None:
        payload["tag"] = tag
        normalized = await _tag_parameters(client, key, client_name, tag, params or {}, catalog_tasks)
        if normalized:
            payload["params"] = normalized
    elif params:
        raise _AnySearchError("AnySearch parameters require a capability tag")
    data = await _request(client, "POST", "/v1/search", key, client_name, payload=payload)
    return _search_results(data, allow_uncited=tag is not None)[:count]


@tool("anysearch_capabilities", parse_docstring=True)
async def anysearch_capabilities_tool(domains: list[str] | None = None) -> str:
    """Discover the live AnySearch catalog.

    Omit domains to list available domains. Request particular domains to read
    their search tags and parameter definitions before targeted search.

    Args:
        domains: Optional list of one to five domain names from the catalog.
    """
    key, _, client_name = await asyncio.to_thread(_settings, "anysearch_capabilities")
    try:
        async with _new_client() as client:
            catalog = await _catalog(client, key, client_name, domains)
    except _AnySearchError as exc:
        return _safe_output(json.dumps({"error": str(exc)}, ensure_ascii=False))
    return _safe_output(json.dumps({"domains": catalog}, ensure_ascii=False))


@tool("anysearch_batch_search", parse_docstring=True)
async def anysearch_batch_search_tool(queries: list[dict[str, JsonValue]]) -> str:
    """Run one to five independent AnySearch queries in parallel.

    Results and individual errors are returned in the original input order.
    Discover the catalog before providing a tag and its parameters.

    Args:
        queries: Each item has a query and optional max_results, tag and JSON-encoded params.
    """
    if not 1 <= len(queries) <= _MAX_BATCH_QUERIES:
        return json.dumps({"error": "AnySearch batch needs one to five queries"})

    key, configured_count, client_name = await asyncio.to_thread(_settings, "anysearch_batch_search")
    catalog_tasks: dict[str, asyncio.Task[list[dict]]] = {}
    async with _new_client() as client:

        async def run(index: int, raw: dict[str, JsonValue]) -> dict[str, object]:
            try:
                item = _SearchItem.model_validate(raw)
            except ValidationError:
                return {"index": index, "error": "Invalid AnySearch query object"}
            try:
                results = await _search(
                    client,
                    key,
                    client_name,
                    item.query,
                    _result_count(item.max_results, configured_count),
                    item.tag,
                    item.params,
                    catalog_tasks=catalog_tasks,
                )
            except _AnySearchError as exc:
                return {"index": index, "query": item.query, "error": str(exc)}
            return {"index": index, "query": item.query, "results": results}

        results = await asyncio.gather(*(run(index, raw) for index, raw in enumerate(queries)))
    return _safe_output(json.dumps(results, ensure_ascii=False))


anysearch_batch_search_tool = _BatchSearchTool(**dict(anysearch_batch_search_tool))
