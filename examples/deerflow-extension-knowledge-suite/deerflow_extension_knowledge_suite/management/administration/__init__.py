"""Bounded WeKnora administration adapter.

Platform authorizes human users and checks resource ownership before dispatch.
Only a typed action can produce an outbound request; the transport owns both
service credentials and never follows redirects or retries an uncertain write.
"""

from __future__ import annotations

import asyncio
import json
import os
import re

import httpx

from ..contracts import ManagementCredentialUnavailable
from ._payloads import MAX_BODY, MODEL_KEYS, approved_model_origin, build_body, model_endpoint_origin, origin, reject_managed_provider, validate_model_spec
from ._project import clean_output, model_usage, project, secret_values
from ._routes import ROUTES, build_query, checked_id, select

__all__ = ["WeKnoraAdministration", "WeKnoraModelInUse"]

_ALIASES = {
    "models_get": "model_get",
    "models_create": "model_create",
    "models_update": "model_update",
    "models_delete": "model_delete",
    "credentials_set": "model_credentials_set",
    "credentials_clear": "model_credentials_clear",
}


def _key(reference):
    value = os.getenv(reference, "") if reference else ""
    if not value or not value.isascii() or any(ord(c) < 33 or ord(c) >= 127 for c in value):
        raise ManagementCredentialUnavailable("WeKnora credential is unavailable")
    return value


class WeKnoraModelInUse(FileExistsError):
    """Fixed conflict message with a bounded reference projection."""

    def __init__(self, details):
        super().__init__("WeKnora model is referenced by existing resources")
        self.details = details


class WeKnoraAdministration:
    def __init__(self, base_url, tenant_id, read_api_key_env, api_key_env, *, transport=None):
        base_url, tenant_id = str(base_url), str(tenant_id)
        origin(base_url, bare=True)
        if not re.fullmatch(r"[1-9][0-9]{0,19}", tenant_id):
            raise ValueError("Invalid workspace identity")
        for reference in (read_api_key_env, api_key_env):
            if reference is not None and (not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", reference)):
                raise ValueError("Invalid credential reference")
        self._base_url = base_url.rstrip("/")
        self._tenant = tenant_id
        self._read_ref = read_api_key_env
        self._write_ref = api_key_env
        self._transport = transport

    async def execute(self, action, *, kb=None, doc=None, tag=None, model=None, field=None, data=None, params=None):
        if not isinstance(action, str):
            raise ValueError("Unknown WeKnora administration action")
        action = _ALIASES.get(action, action)
        route = ROUTES.get(action)
        if route is None:
            raise ValueError("Unknown WeKnora administration action")
        given = {"kb": kb, "doc": doc, "tag": tag, "model": model, "field": field}
        supplied = {name for name, value in given.items() if value is not None}
        if supplied != set(route.ids.split()):
            raise ValueError("Invalid operation scope")
        ids = {name: checked_id(name, given[name]) for name in supplied}
        query = build_query(action, {} if params is None else params)
        payload = build_body(action, data, ids)
        credentials = self._credentials(route, payload)
        if action == "model_update":
            current = await self.execute("model_get", model=ids["model"])
            payload = self._merge_model(current, payload)
        elif action == "model_credentials_set":
            current = await self.execute("model_get", model=ids["model"])
            if current.get("is_builtin") is True or current.get("source") != "remote":
                raise ValueError("Model credentials require an approved remote model")
            self._validate_saved_connection(current.get("parameters", {}))
        return await self._dispatch(action, route, ids, query, payload, credentials)

    async def test_registered_draft(self, action, data):
        model_type = {
            "model_test_text": "KnowledgeQA",
            "model_test_embedding": "Embedding",
            "model_test_rerank": "Rerank",
        }.get(action)
        if model_type is None:
            raise ValueError("Unsupported model test")
        provider = data.get("provider")
        explicit_provider = isinstance(provider, str) and re.fullmatch(r"[a-z0-9_-]{1,64}", provider)
        # v0.8.3 chooses signing credentials before resolving the rerank vendor.
        if action == "model_test_rerank" and not explicit_provider:
            raise ValueError("Rerank testing requires an explicit canonical provider")
        if os.getenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "").strip():
            return await self.execute(action, data=data)
        endpoint = await self._registered_model_endpoint(provider, data.get("baseUrl"), model_type, data.get("apiKey"))
        return await self._dispatch_registered_model(action, data, endpoint)

    async def create_registered_model(self, data):
        if os.getenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "").strip():
            return await self.execute("models_create", data=data)
        params = data["parameters"]
        endpoint = await self._registered_model_endpoint(params.get("provider"), params.get("base_url"), data.get("type"), params.get("api_key"))
        return await self._dispatch_registered_model("model_create", data, endpoint)

    async def _registered_model_endpoint(self, provider, endpoint, model_type, api_key):
        if not isinstance(provider, str) or not re.fullmatch(r"[a-z0-9_-]{1,64}", provider):
            raise ValueError("Select an explicit provider for the registered connection")
        reject_managed_provider(provider)
        if not api_key:
            raise ValueError("Enter the draft API key instead of inheriting provider defaults")
        model_endpoint_origin(endpoint)
        rows = await self.execute("models_list")
        for current in rows:
            params = current.get("parameters")
            if (
                str(current.get("tenant_id")) == self._tenant
                and current.get("is_builtin") is False
                and current.get("status") == "active"
                and current.get("source") == "remote"
                # WeKnora's generic OpenAI-compatible provider uses the supplied
                # base for all three types. Keep type-specific vendors pinned.
                and (current.get("type") == model_type or provider == "generic")
                and current.get("configuration_editable") is not False
                and isinstance(params, dict)
                and params.get("provider") == provider
                and params.get("base_url") == endpoint
            ):
                return params["base_url"]
        raise ValueError("Test and save this new connection in WeKnora first")

    async def _dispatch_registered_model(self, action, data, endpoint):
        payload = build_body(action, data, {}, registered_endpoint=endpoint)
        route = ROUTES[action]
        return await self._dispatch(action, route, {}, {}, payload, self._credentials(route, payload))

    def _credentials(self, route, payload):
        key = _key(self._read_ref if route.key == "read" else self._write_ref)
        if route.key == "write" and self._read_ref and os.getenv(self._read_ref) == key:
            raise ManagementCredentialUnavailable("Distinct WeKnora credentials are required")
        held_keys = {value for ref in (self._read_ref, self._write_ref) if ref and (value := os.getenv(ref))}
        request_secrets = secret_values(payload)
        if held_keys & request_secrets:
            raise ValueError("Do not submit WeKnora service credentials as provider credentials")
        return key, held_keys, request_secrets

    async def _dispatch(self, action, route, ids, query, payload, credentials):
        key, held_keys, request_secrets = credentials
        path = "/api/v1" + route.path.format(**ids)
        envelope = await self._request(route, path, key, query, payload, held_keys)
        output = project(action, envelope.get("data"), ids, self._tenant, query, envelope)
        # Remove credentials even if the upstream unexpectedly echoes a
        # submitted value under a normally safe field (e.g. name or label).
        return clean_output(output, held_keys | request_secrets)

    @staticmethod
    def _validate_saved_connection(parameters):
        # The connection comes from WeKnora's lookup of the scoped saved
        # model, not from the settings or credential write request.
        reject_managed_provider(parameters.get("provider"))
        endpoint = parameters.get("base_url")
        if os.getenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "").strip():
            approved_model_origin(endpoint)
        else:
            model_endpoint_origin(endpoint)

    @staticmethod
    def _merge_model(current, edits):
        parameters = current.get("parameters", {})
        changed = edits.get("parameters", {})
        if current.get("configuration_editable") is False:
            raise ValueError("Model has advanced configuration requiring the upstream editor")
        if current.get("is_builtin") is True or current.get("type") not in {"KnowledgeQA", "Embedding", "Rerank"} or current.get("source") != "remote":
            raise ValueError("Only an approved remote model can be changed")
        for field in ("source", "type"):
            if field in edits and edits[field] != current.get(field):
                raise ValueError("Create a new model instead of changing its connection")
        for field in ("provider", "base_url", "interface_type", "app_id"):
            if field in changed and changed[field] != parameters.get(field):
                # WeKnora preserves credentials on model PUT. Do not move
                # them to a different vendor, account or endpoint.
                raise ValueError("Create a new model instead of changing its connection")
        WeKnoraAdministration._validate_saved_connection(parameters)
        if "spec" in changed:
            validate_model_spec(changed["spec"], current["type"])
        present = {name: value for name, value in select(current, MODEL_KEYS).items() if value is not None}
        merged = {**parameters, **changed}
        for nested in ("embedding_parameters", "spec"):
            if isinstance(parameters.get(nested), dict) and isinstance(changed.get(nested), dict):
                merged[nested] = {**parameters[nested], **changed[nested]}
        return {**present, **edits, "parameters": merged}

    async def _request(self, route, path, key, query, payload, held_keys):
        options = {"params": query} if query else {}
        if payload is not None:
            options["json"] = payload
        try:
            # httpx may load TLS trust stores while constructing a client.
            client = await asyncio.to_thread(
                httpx.AsyncClient,
                base_url=self._base_url,
                headers={"X-API-Key": key, "X-Tenant-ID": self._tenant},
                follow_redirects=False,
                trust_env=False,
                timeout=30,
                transport=self._transport,
            )
            async with client, client.stream(route.method, path, **options) as response:
                status = response.status_code
                if status in {401, 403}:
                    raise PermissionError("WeKnora denied access")
                if status == 404:
                    raise FileNotFoundError("WeKnora resource is unavailable")
                if status == 409:
                    raise FileExistsError("WeKnora reported a resource conflict")
                if status in {400, 422}:
                    if route == ROUTES["model_delete"]:
                        try:
                            detail = model_usage(await _bounded_json(response))
                        except (RuntimeError, UnicodeError, json.JSONDecodeError, RecursionError):
                            detail = None
                        if detail is not None:
                            raise WeKnoraModelInUse(clean_output(detail, held_keys))
                    raise ValueError("WeKnora rejected the operation")
                if status == 204 and route.method != "GET":
                    return {}
                if status not in {200, 201, 202}:
                    raise RuntimeError("WeKnora operation failed; read current state before retrying")
                result = await _bounded_json(response)
        except (httpx.HTTPError, UnicodeError, json.JSONDecodeError, RecursionError):
            raise RuntimeError("WeKnora response unavailable; read current state before retrying") from None
        if not isinstance(result, dict) or result.get("success") is not True:
            raise RuntimeError("Invalid WeKnora response")
        return result


async def _bounded_json(response):
    body = bytearray()
    async for part in response.aiter_bytes():
        if len(body) + len(part) > MAX_BODY:
            raise RuntimeError("WeKnora response exceeds limit")
        body.extend(part)
    return json.loads(body)
