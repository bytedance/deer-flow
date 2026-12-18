"""Request-scoped user context for user-based authorization.

This module holds a :class:`~contextvars.ContextVar` that the gateway's
auth middleware sets after a successful authentication. Repository
methods read the contextvar via a sentinel default parameter, letting
routers stay free of ``user_id`` boilerplate.

Three-state semantics for the repository ``user_id`` parameter (the
consumer side of this module lives in ``deerflow.persistence.*``):

- ``_AUTO`` (module-private sentinel, default): read from contextvar;
  raise :class:`RuntimeError` if unset.
- Explicit ``str``: use the provided value, overriding contextvar.
- Explicit ``None``: no WHERE clause — used only by migration scripts
  and admin CLIs that intentionally bypass isolation.

Dependency direction
--------------------
``persistence`` (lower layer) reads from this module; ``gateway.auth``
(higher layer) writes to it. ``CurrentUser`` is defined here as a
:class:`typing.Protocol` so that ``persistence`` never needs to import
the concrete ``User`` class from ``gateway.auth.models``. Any object
with an ``.id: str`` attribute structurally satisfies the protocol.

Asyncio semantics
-----------------
``ContextVar`` is task-local under asyncio, not thread-local. Each
FastAPI request runs in its own task, so the context is naturally
isolated. ``asyncio.create_task`` and ``asyncio.to_thread`` inherit the
parent task's context, which is typically the intended behaviour; if
a background task must *not* see the foreground user, wrap it with
``contextvars.copy_context()`` to get a clean copy.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar, Token
from typing import Any, Final, Protocol, runtime_checkable


@runtime_checkable
class CurrentUser(Protocol):
    """Structural type for the current authenticated user.

    Any object with an ``.id: str`` attribute satisfies this protocol.
    Concrete implementations live in ``app.gateway.auth.models.User``.
    """

    id: str


_current_user: Final[ContextVar[CurrentUser | None]] = ContextVar("deerflow_current_user", default=None)
_embedded_storage_owner: Final[ContextVar[str | None]] = ContextVar("deerflow_embedded_storage_owner", default=None)
_authenticated_user_id: Final[ContextVar[str | None]] = ContextVar("deerflow_authenticated_user_id", default=None)


@contextmanager
def bind_authenticated_user(user_id: str | None) -> Iterator[None]:
    """Bind verified end-user identity at a trusted host authentication boundary.

    Storage ownership alone is not authentication: internal and auth-disabled
    callers also have user IDs. Bind ``None`` for them, and never derive this
    value from run context, configuration, request parameters or model input.
    Child tasks/threads inherit this proof; a fresh context fails closed.
    """
    if user_id is not None and (not isinstance(user_id, str) or not user_id.strip() or user_id != user_id.strip()):
        raise ValueError("Authenticated user ID must be a nonblank exact host identity")
    token = _authenticated_user_id.set(user_id)
    try:
        yield
    finally:
        _authenticated_user_id.reset(token)


def get_authenticated_user_id() -> str | None:
    """Return host-verified end-user identity, without a storage-ID fallback."""
    return _authenticated_user_id.get()


def bind_execution_proof(owner: str | None, authenticated_user_id: str | None) -> AbstractContextManager[None]:
    """Narrow a verified host binding to its execution owner, before storage fallback."""
    return bind_authenticated_user(authenticated_user_id if authenticated_user_id == owner else None)


def set_current_user(user: CurrentUser | None) -> Token[CurrentUser | None]:
    """Set or clear the current user for this async task.

    Returns a reset token that should be passed to
    :func:`reset_current_user` in a ``finally`` block to restore the
    previous context.
    """
    return _current_user.set(user)


def reset_current_user(token: Token[CurrentUser | None]) -> None:
    """Restore the context to the state captured by ``token``."""
    _current_user.reset(token)


@contextmanager
def bind_embedded_user(caller: CurrentUser | None, owner: str | None, authenticated_user_id: str | None) -> Iterator[None]:
    """Align context-only storage helpers with one SDK step, including cleanup.

    The host user and its proof are independent. Retain each only if it
    matched the execution owner at entry, before any storage fallback.
    """
    user_token = set_current_user(caller if caller is not None and str(caller.id) == owner else None)
    storage_token = _embedded_storage_owner.set(owner)
    try:
        with bind_execution_proof(owner, authenticated_user_id):
            yield
    finally:
        _embedded_storage_owner.reset(storage_token)
        reset_current_user(user_token)


def get_current_user() -> CurrentUser | None:
    """Return the current user, or ``None`` if unset.

    Safe to call in any context. Used by code paths that can proceed
    without a user (e.g. migration scripts, public endpoints).
    """
    return _current_user.get()


def require_current_user() -> CurrentUser:
    """Return the current user, or raise :class:`RuntimeError`.

    Used by repository code that must not be called outside a
    request-authenticated context. The error message is phrased so
    that a caller debugging a stack trace can locate the offending
    code path.
    """
    user = _current_user.get()
    if user is None:
        raise RuntimeError("repository accessed without user context")
    return user


# ---------------------------------------------------------------------------
# Effective user_id helpers (filesystem isolation)
# ---------------------------------------------------------------------------

DEFAULT_USER_ID: Final[str] = "default"


def get_effective_user_id() -> str:
    """Return the current user's ID, the SDK turn's storage owner or DEFAULT_USER_ID.

    Unlike :func:`require_current_user` this never raises — it is designed
    for filesystem-path resolution where a valid user bucket is always needed.
    """
    user = _current_user.get()
    if user is None:
        return _embedded_storage_owner.get() or DEFAULT_USER_ID
    return str(user.id)


def _storage_user_id_from_auth_identity(identity: object | None) -> str | None:
    """Return a stable storage-safe ID for a LangGraph auth identity."""
    if not isinstance(identity, str) or not identity:
        return None

    # LangGraph permits arbitrary strings (commonly email addresses) for
    # BaseUser.identity, while DeerFlow's user directories require a narrower
    # charset. Keep the normalization at the auth boundary so graph
    # construction and runtime middleware always select the same bucket.
    from deerflow.config.paths import make_safe_user_id

    return make_safe_user_id(identity)


def _user_id_from_auth_user(user: object | None) -> str | None:
    if isinstance(user, Mapping):
        identity = user.get("identity")
    else:
        identity = getattr(user, "identity", None)
    return _storage_user_id_from_auth_identity(identity)


def _user_id_from_langgraph_config(config: object | None) -> str | None:
    if not isinstance(config, Mapping):
        return None
    configurable = config.get("configurable")
    if not isinstance(configurable, Mapping):
        return None

    user_id = _storage_user_id_from_auth_identity(configurable.get("langgraph_auth_user_id"))
    if user_id:
        return user_id
    return _user_id_from_auth_user(configurable.get("langgraph_auth_user"))


def _context_user_id(context: object | None) -> str | None:
    if isinstance(context, Mapping) and (user_id := context.get("user_id")):
        return str(user_id)
    return None


def resolve_config_user_id(config: object | None) -> str:
    """Keep the legacy configurable.user_id fallback for storage and prompt assembly."""
    context = config.get("context") if isinstance(config, Mapping) else None
    configurable = config.get("configurable") if isinstance(config, Mapping) else None
    return _user_id_from_langgraph_config(config) or _context_user_id(context) or _context_user_id(configurable) or _ambient_owner_if_omitted(context) or DEFAULT_USER_ID


def resolve_config_owner(config: object | None) -> str | None:
    """Match tool execution, which never takes a caller from legacy storage config."""
    context = config.get("context") if isinstance(config, Mapping) else None
    return _user_id_from_langgraph_config(config) or _context_owner(context)


def _context_owner(context: object | None) -> str | None:
    return _context_user_id(context) or _ambient_owner_if_omitted(context)


def _ambient_owner_if_omitted(context: object | None) -> str | None:
    # A caller captured as anonymous must stay anonymous on a reused worker.
    if isinstance(context, Mapping) and "user_id" in context:
        return None
    user = get_current_user()
    return str(user.id) if user is not None and user.id else None


def resolve_runtime_user_id(runtime: object | None) -> str:
    """Resolve the storage bucket for tools and middleware, including local runs."""
    return resolve_runtime_owner(runtime) or DEFAULT_USER_ID


def resolve_runtime_owner(runtime: object | None) -> str | None:
    """Resolve the execution owner without inventing one for local storage.

    Resolution order (most authoritative first):
      1. ``runtime.server_info.user.identity`` — populated by current LangGraph
         runtimes from Agent Server's authenticated user. Unlike ordinary run
         context, this is server-owned.
      2. ``config["configurable"]["langgraph_auth_user_id"]`` — populated by
         LangGraph Server from the deployment's ``@auth.authenticate`` result.
         This supports older runtimes and code paths without ``server_info``.
      3. ``runtime.context["user_id"]`` — set by ``inject_authenticated_user_context``
         in the gateway from the auth-validated ``request.state.user``. This is
         the only source that survives boundaries where the contextvar may have
         been lost (background tasks scheduled outside the request task,
         worker pools that don't copy_context, future cross-process drivers).
      4. Only if the context omits ``user_id``, the ``_current_user`` ContextVar — set by the auth middleware at
         request entry. Reliable for in-task work; copied by ``asyncio``
         child tasks and by ``ContextThreadPoolExecutor``.

    Use ``resolve_runtime_user_id`` for storage (custom agents, memory, uploads).
    """
    server_info = getattr(runtime, "server_info", None)
    server_user_id = _user_id_from_auth_user(getattr(server_info, "user", None))
    return server_user_id or resolve_context_owner(getattr(runtime, "context", None))


def runtime_authorization_context(runtime: object) -> dict[str, Any]:
    """Preserve policy inputs but authorize the execution owner, before storage fallback."""
    context = getattr(runtime, "context", None)
    result = dict(context) if isinstance(context, Mapping) else {}
    result["user_id"] = resolve_runtime_owner(runtime)
    return result


def resolve_context_owner(context: object | None) -> str | None:
    """Capture the caller before a nested SDK graph replaces the active runnable config."""
    return _user_id_from_langgraph_auth() or _context_owner(context)


def _user_id_from_langgraph_auth() -> str | None:
    """Return the authenticated LangGraph Server user id, if available.

    LangGraph Server reserves the ``langgraph_auth_user`` and
    ``langgraph_auth_user_id`` configurable keys and populates them from the
    deployment's ``@auth.authenticate`` result. ``get_config()`` raises when
    called outside a runnable context, which simply means this identity channel
    is unavailable.
    """
    try:
        from langgraph.config import get_config

        config = get_config()
    except RuntimeError:
        return None

    return _user_id_from_langgraph_config(config)


# ---------------------------------------------------------------------------
# Sentinel-based user_id resolution
# ---------------------------------------------------------------------------
#
# Repository methods accept a ``user_id`` keyword-only argument that
# defaults to ``AUTO``. The three possible values drive distinct
# behaviours; see the docstring on :func:`resolve_user_id`.


class _AutoSentinel:
    """Singleton marker meaning 'resolve user_id from contextvar'."""

    _instance: _AutoSentinel | None = None

    def __new__(cls) -> _AutoSentinel:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "<AUTO>"


AUTO: Final[_AutoSentinel] = _AutoSentinel()


def resolve_user_id(
    value: str | None | _AutoSentinel,
    *,
    method_name: str = "repository method",
) -> str | None:
    """Resolve the user_id parameter passed to a repository method.

    Three-state semantics:

    - :data:`AUTO` (default): read from contextvar; raise
      :class:`RuntimeError` if no user is in context. This is the
      common case for request-scoped calls.
    - Explicit ``str``: use the provided id verbatim, overriding any
      contextvar value. Useful for tests and admin-override flows.
    - Explicit ``None``: no filter — the repository should skip the
      user_id WHERE clause entirely. Reserved for migration scripts
      and CLI tools that intentionally bypass isolation.
    """
    if isinstance(value, _AutoSentinel):
        user = _current_user.get()
        if user is None:
            raise RuntimeError(f"{method_name} called with user_id=AUTO but no user context is set; pass an explicit user_id, set the contextvar via auth middleware, or opt out with user_id=None for migration/CLI paths.")
        # Coerce to ``str`` at the boundary: ``User.id`` is typed as
        # ``UUID`` for the API surface, but the persistence layer
        # stores ``user_id`` as ``String(64)`` and aiosqlite cannot
        # bind a raw UUID object to a VARCHAR column ("type 'UUID' is
        # not supported"). Honour the documented return type here
        # rather than ripple a type change through every caller.
        return str(user.id)
    return value
