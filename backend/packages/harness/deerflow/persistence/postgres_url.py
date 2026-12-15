"""Adapt PostgreSQL URLs for the async ORM without weakening security options."""

import re
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import event
from sqlalchemy.dialects import plugins
from sqlalchemy.engine import URL, CreateEnginePlugin, Engine, make_url

_PLUGIN = "deerflow_asyncpg_options"


def normalize_asyncpg_url(uri: str) -> str:
    """Validate libpq options and translate SSL modes for asyncpg."""
    url = make_url(uri)
    if url.drivername not in {"postgres", "postgresql", "postgresql+asyncpg"}:
        raise ValueError("Expected a PostgreSQL URL for asyncpg")
    # SQLAlchemy drops blank query values; validate security options before
    # an explicit empty setting could be mistaken for a missing setting.
    # libpq treats '+' literally, while parse_qs and SQLAlchemy read it as a space.
    options = parse_qs(urlsplit(uri).query.replace("+", "%2B"), keep_blank_values=True)
    if "channel_binding" in options:
        raise ValueError("channel_binding is not supported by asyncpg")
    query = dict(url.query)
    for key in ("application_name", "connect_timeout"):
        values = options.get(key)
        if values is None:
            continue
        if len(values) != 1 or (key == "connect_timeout" and not re.fullmatch(r"[+-]?[0-9]+", values[0])):
            raise ValueError(f"Invalid or repeated {key} in PostgreSQL URL")
        query[key] = values[0]
    for key in ("ssl", "sslmode"):
        values = options.get(key)
        if values is not None and (len(values) != 1 or values[0] not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}):
            raise ValueError(f"Invalid or repeated {key} in PostgreSQL URL")
    if "sslmode" in query:
        mode = query.pop("sslmode")
        if "ssl" in query and query["ssl"] != mode:
            raise ValueError("Conflicting ssl and sslmode in PostgreSQL URL")
        query["ssl"] = mode
    return with_asyncpg_options(url.set(drivername="postgresql+asyncpg", query=query))


def with_asyncpg_options(url: str | URL) -> str:
    """Opt in via the URL so direct create_async_engine callers also translate options."""
    parsed = make_url(url)
    if parsed.drivername == "postgresql+asyncpg" and {"application_name", "connect_timeout"}.intersection(parsed.query):
        if _PLUGIN not in parsed.normalized_query.get("plugin", ()):
            parsed = parsed.update_query_dict({"plugin": _PLUGIN}, append=True)
    elif isinstance(url, str):
        return url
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
            params["server_settings"] = {"application_name": params.pop("application_name"), **params.get("server_settings", {})}
        if "connect_timeout" in params:
            timeout = int(params.pop("connect_timeout"))
            params.setdefault("timeout", max(2, timeout) if timeout > 0 else None)


plugins.register(_PLUGIN, __name__, "AsyncpgOptions")
