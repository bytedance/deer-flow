"""Adapt PostgreSQL URLs for the async ORM without weakening security options."""

import math
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url

_libpq_options_hook_installed = False


def _translate_libpq_connect_options(dialect, conn_rec, cargs, cparams):
    """Map libpq ``application_name`` / ``connect_timeout`` to asyncpg keywords.

    SQLAlchemy's asyncpg dialect forwards URL query keys straight to
    ``asyncpg.connect()``, which rejects these two libpq options with
    ``TypeError: connect() got an unexpected keyword argument``. asyncpg takes
    the application name inside ``server_settings`` and the connection timeout
    as ``timeout`` (seconds, float).
    """
    if dialect.driver != "asyncpg":
        return None
    if "application_name" not in cparams and "connect_timeout" not in cparams:
        return None
    application_name = cparams.pop("application_name", None)
    connect_timeout = cparams.pop("connect_timeout", None)
    if isinstance(application_name, tuple | list) or isinstance(connect_timeout, tuple | list):
        raise ValueError("Repeated application_name or connect_timeout in PostgreSQL URL")
    if application_name is not None:
        server_settings = cparams.get("server_settings")
        server_settings = dict(server_settings) if server_settings else {}
        # An explicit application_name in connect_args wins over the URL.
        server_settings.setdefault("application_name", application_name)
        cparams["server_settings"] = server_settings
    if connect_timeout is not None and "timeout" not in cparams:
        try:
            seconds = float(connect_timeout)
        except (TypeError, ValueError):
            raise ValueError("Invalid connect_timeout in PostgreSQL URL") from None
        if not math.isfinite(seconds):
            raise ValueError("Invalid connect_timeout in PostgreSQL URL")
        # libpq treats 0 as "wait indefinitely" and enforces a 2 second minimum.
        cparams["timeout"] = None if seconds <= 0 else max(seconds, 2.0)
    return None


def _install_libpq_connect_options_hook() -> None:
    global _libpq_options_hook_installed
    if _libpq_options_hook_installed:
        return
    event.listen(Engine, "do_connect", _translate_libpq_connect_options)
    _libpq_options_hook_installed = True


_install_libpq_connect_options_hook()


def normalize_asyncpg_url(uri: str) -> str:
    """Translate libpq SSL modes and reject unsupported authentication options."""
    url = make_url(uri)
    if url.drivername not in {"postgres", "postgresql", "postgresql+asyncpg"}:
        raise ValueError("Expected a PostgreSQL URL for asyncpg")
    # SQLAlchemy drops blank query values; validate security options before
    # an explicit empty setting could be mistaken for a missing setting.
    options = parse_qs(urlsplit(uri).query, keep_blank_values=True)
    if "channel_binding" in options:
        raise ValueError("channel_binding is not supported by asyncpg")
    for key in ("ssl", "sslmode"):
        values = options.get(key)
        if values is not None and (len(values) != 1 or values[0] not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}):
            raise ValueError(f"Invalid or repeated {key} in PostgreSQL URL")
    query = dict(url.query)
    if "sslmode" in query:
        mode = query.pop("sslmode")
        if "ssl" in query and query["ssl"] != mode:
            raise ValueError("Conflicting ssl and sslmode in PostgreSQL URL")
        query["ssl"] = mode
    return url.set(drivername="postgresql+asyncpg", query=query).render_as_string(hide_password=False)
