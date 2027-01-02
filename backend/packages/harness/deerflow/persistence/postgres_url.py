"""Adapt PostgreSQL URLs for the async ORM without weakening security options."""

import re
from collections.abc import Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import event
from sqlalchemy.dialects import plugins
from sqlalchemy.engine import URL, CreateEnginePlugin, Engine, make_url

_PLUGIN = "deerflow_asyncpg_options"


def _libpq_query(uri: str | URL) -> Mapping[str, Sequence[str]]:
    if isinstance(uri, URL):
        return uri.normalized_query
    # SQLAlchemy drops blank query values; validate security options before
    # an explicit empty setting could be mistaken for a missing setting.
    # libpq treats '+' literally, while parse_qs and SQLAlchemy read it as a space.
    return parse_qs(urlsplit(uri).query.replace("+", "%2B"), keep_blank_values=True)


def normalize_asyncpg_url(uri: str) -> str:
    """Validate libpq options and translate SSL modes for asyncpg."""
    url = make_url(uri)
    if url.drivername not in {"postgres", "postgresql", "postgresql+asyncpg"}:
        raise ValueError("Expected a PostgreSQL URL for asyncpg")
    options = _libpq_query(uri)
    if "channel_binding" in options:
        raise ValueError("channel_binding is not supported by asyncpg")
    query = dict(url.query)
    for key in ("ssl", "sslmode"):
        values = options.get(key)
        if values is not None and (len(values) != 1 or values[0] not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}):
            raise ValueError(f"Invalid or repeated {key} in PostgreSQL URL")
    if "sslmode" in query:
        mode = query.pop("sslmode")
        if "ssl" in query and query["ssl"] != mode:
            raise ValueError("Conflicting ssl and sslmode in PostgreSQL URL")
        query["ssl"] = mode
    return _render_url(url.set(drivername="postgresql+asyncpg", query=query), _connection_options(options))


def with_asyncpg_options(url: str | URL) -> str:
    """Opt in via the URL so direct create_async_engine callers also translate options."""
    parsed = make_url(url)
    options = _connection_options(_libpq_query(url)) if parsed.drivername == "postgresql+asyncpg" else {}
    if not options and isinstance(url, str):
        return url
    return _render_url(parsed, options)


def _connection_options(options: Mapping[str, Sequence[str]]) -> dict[str, str]:
    translated = {}
    for key in ("application_name", "connect_timeout"):
        values = options.get(key)
        if values is None:
            continue
        if len(values) != 1 or (key == "connect_timeout" and not re.fullmatch(r"[+-]?[0-9]+", values[0])):
            raise ValueError(f"Invalid or repeated {key} in PostgreSQL URL")
        translated[key] = values[0]
    return translated


def _render_url(parsed: URL, options: dict[str, str]) -> str:
    if options:
        parsed = parsed.update_query_dict(options)
        if _PLUGIN not in parsed.normalized_query.get("plugin", ()):
            parsed = parsed.update_query_dict({"plugin": _PLUGIN}, append=True)
    # Keep spaces unambiguous if this URL is normalized again.
    base, separator, encoded = parsed.render_as_string(hide_password=False).partition("?")
    return base + separator + encoded.replace("+", "%20")


class AsyncpgOptions(CreateEnginePlugin):
    def update_url(self, url: URL) -> URL:
        # Keep the options in engine.url for Alembic's independent connection.
        return url

    def engine_created(self, engine: Engine) -> None:
        event.listen(engine, "do_connect", self.adapt_options)

    @staticmethod
    def adapt_options(_dialect, _record, _args, params):
        if "application_name" in params:
            settings = params.get("server_settings") or {}
            params["server_settings"] = {"application_name": params.pop("application_name"), **settings}
        if "connect_timeout" in params:
            timeout = int(params.pop("connect_timeout"))
            params.setdefault("timeout", max(2, timeout) if timeout > 0 else None)


plugins.register(_PLUGIN, __name__, "AsyncpgOptions")
