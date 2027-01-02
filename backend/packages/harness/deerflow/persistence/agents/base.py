"""Abstract interface for custom agent definition storage.

Two implementations:
- :class:`FileAgentStore` — the historical per-user on-disk layout
  (``config.yaml`` + ``SOUL.md``), still the default and behaviourally
  unchanged.
- :class:`SqlAgentStore` — a row per agent in the shared SQL persistence
  layer, so every node in a multi-instance deployment sees the same agents.

The store is deliberately **synchronous**. Its consumers — the LangGraph graph
factory (``make_lead_agent``), the ``setup_agent`` / ``update_agent`` tools, and
the GitHub agent registry — are synchronous and may run on the event loop or in
a separate process from the gateway, where an async engine cannot be driven.
Async HTTP routes call the store via ``asyncio.to_thread`` (the same pattern the
agents router already uses for filesystem work).

``user_id`` semantics (kept identical to the pre-refactor free functions in
:mod:`deerflow.config.agents_config`, which is what makes the file backend a
behaviour-neutral move): ``None`` resolves to the effective user from the
request context — ``"default"`` in no-auth mode — via
:func:`deerflow.runtime.user_context.get_effective_user_id`. This is filesystem
bucket semantics, distinct from the AUTO/None sentinel used by the async
``thread_meta`` repositories.
"""

from __future__ import annotations

import abc
import logging
from collections.abc import Hashable, Iterable, Sequence
from typing import Any, Literal, NamedTuple

from pydantic import ValidationError

from deerflow.config.agents_config import AgentConfig, AgentDefinition

logger = logging.getLogger(__name__)


def parse_agent_config(data: dict[str, Any], name: str) -> AgentConfig:
    """Build an :class:`AgentConfig` from a raw config *document*, shared by both backends.

    Sets ``name`` from the natural key when the document omits it and strips
    unknown keys (e.g. a legacy ``prompt_file``) before validation — identical
    to the pre-refactor ``load_agent_config``.
    """
    data = dict(data)
    if "name" not in data:
        data["name"] = name
    known_fields = set(AgentConfig.model_fields.keys())
    data = {k: v for k, v in data.items() if k in known_fields}
    # A bare ``description:`` in YAML, or a null the agents API used to store,
    # means "no description"; read it as the default instead of failing.
    if "description" in data and data["description"] is None:
        data["description"] = ""
    try:
        return AgentConfig(**data)
    except ValidationError as exc:
        if not any(error["loc"] == ("display_name",) for error in exc.errors()):
            raise
        # A cosmetic value in old/hand-edited storage must not make the agent
        # inaccessible. Retry only without that field: other errors still fail.
        data.pop("display_name", None)
        config = AgentConfig(**data)
        logger.warning("Ignoring invalid stored agent display_name for agent %r", name)
        return config


# Delete outcome, mirroring the agents router's result:
# a row/dir was removed ("deleted"); only a legacy shared-layout entry exists,
# which the current write path never removes ("legacy"); nothing was there
# ("missing"); or a per-user directory exists holding memory/facts data but is
# not a custom agent (no config.yaml), so it is preserved rather than deleting a
# user's memory ("not-custom-agent", #4279).
AgentDeleteOutcome = Literal["deleted", "legacy", "missing", "not-custom-agent"]


class AgentExistsError(Exception):
    """Raised by :meth:`AgentStore.create` when ``(user_id, name)`` already exists."""


class AgentShareConflictError(Exception):
    """Raised by :meth:`AgentStore.set_shares` when a group already gets another owner's agent of that name."""


class AgentSharingUnsupportedError(Exception):
    """Raised by the share methods of a backend that cannot share agents."""


class AgentShare(NamedTuple):
    """One group an agent is shared with, as asserted by one OIDC provider."""

    provider: str
    group: str


class AgentStore(abc.ABC):
    """Agent definitions by ``(user_id, name)``.

    Every method except :meth:`shared_owner`, :meth:`get_shared` and
    :meth:`list_shared` sees only the agents ``user_id`` owns, so a write can
    never reach a shared agent through a member. The loaders in
    ``config/agents_config.py`` add the shared agents to the read path.
    """

    @abc.abstractmethod
    def get(self, name: str, *, user_id: str | None = None) -> AgentConfig:
        """Return the agent's config.

        Raises :class:`FileNotFoundError` if the agent does not exist — the
        historical contract that ``routers/agents.py`` and ``update_agent`` rely
        on to surface a 404 / "does not exist" error.
        """

    @abc.abstractmethod
    def exists(self, name: str, *, user_id: str | None = None) -> bool:
        """Return whether ``name`` is already taken for ``user_id``.

        Consistent with :meth:`create`'s conflict rule (so an "available" name
        never then 409s): the file backend treats any per-user or legacy
        directory as taken; the db backend checks for a row.
        """

    @abc.abstractmethod
    def get_soul(self, name: str, *, user_id: str | None = None) -> str | None:
        """Return the agent's ``SOUL.md`` content, or ``None`` if unset/empty."""

    def get_definition(self, name: str, *, user_id: str | None = None) -> AgentDefinition:
        """Return config and SOUL together; the db backend reads both from one row. Raises like :meth:`get`."""
        from deerflow.runtime.user_context import get_effective_user_id

        effective_user = user_id or get_effective_user_id()
        return AgentDefinition(self.get(name, user_id=effective_user), self.get_soul(name, user_id=effective_user), owner_user_id=effective_user)

    def resolve_with_owner(self, name: str, *, user_id: str | None = None) -> tuple[AgentConfig, str | None]:
        """Return ``(config, owner_user_id)`` for ``name`` visible to ``user_id``.

        Resolves the caller's own agent first, falling back to a group-shared
        agent when supported. ``owner_user_id`` identifies the owner of the
        underlying custom agent record (or ``None`` for a legacy unscoped
        file-layout agent). Raises :class:`FileNotFoundError` when no agent is
        visible to ``user_id``.
        """
        from deerflow.runtime.user_context import get_effective_user_id

        effective_user = user_id or get_effective_user_id()
        try:
            return self.get(name, user_id=effective_user), effective_user
        except FileNotFoundError:
            shared = self.get_shared(name, user_id=effective_user)
            if shared is None:
                raise
            return shared.config, self.shared_owner(name, user_id=effective_user)

    @abc.abstractmethod
    def list(self, *, user_id: str | None = None) -> list[AgentConfig]:
        """Return every custom agent owned by ``user_id``, sorted by name."""

    def list_definitions(self, *, user_id: str | None = None) -> Sequence[AgentDefinition]:
        """Return :meth:`list` with each agent's SOUL."""
        return [AgentDefinition(config, self.get_soul(config.name, user_id=user_id)) for config in self.list(user_id=user_id)]

    @abc.abstractmethod
    def list_all(self) -> list[tuple[str, AgentConfig]]:
        """Return ``(user_id, config)`` for every agent across all owners.

        Used by the GitHub registry, which scans all users' agents for repo
        bindings. Ordering is deterministic (by ``user_id`` then name).
        """

    @abc.abstractmethod
    def create(self, name: str, config: dict, soul: str, *, user_id: str | None = None) -> None:
        """Persist a new agent from the config *document* each write surface builds.

        ``config`` is the raw dict the caller assembled (the same one previously
        written to ``config.yaml``); passing the document rather than a
        re-serialized :class:`AgentConfig` keeps the on-disk bytes and the
        "only present keys are written" behaviour identical to the pre-refactor
        writers. Raises :class:`AgentExistsError` on an existing ``(user_id, name)``.
        """

    @abc.abstractmethod
    def update(self, name: str, config: dict | None, soul: str | None, *, user_id: str | None = None, must_exist: bool = False) -> None:
        """Write an agent's config and/or soul (upsert).

        ``config`` / ``soul`` are each independently optional: ``None`` means
        "leave that part unchanged" — the agents router updates config only when
        a config field changed, and soul only when one was supplied. Creates the
        record if it does not exist (the ``setup_agent`` / first-write path).
        With ``must_exist`` it raises :class:`FileNotFoundError` instead, so an
        edit can never leave ``user_id`` with an agent they did not create.
        """

    @abc.abstractmethod
    def delete(self, name: str, *, user_id: str | None = None) -> AgentDeleteOutcome:
        """Delete an agent and its co-located memory, returning the outcome."""

    @abc.abstractmethod
    def signature(self) -> Hashable:
        """Return an opaque change token for cache invalidation.

        Equal tokens mean "nothing changed since last read". The GitHub registry
        keys its cache off this instead of ``stat()`` so it works for both
        backends (a content digest of each agent's config.yaml and SOUL.md for
        ``file``; a deterministic digest of stored agent contents for ``db``).
        """

    def snapshot(self) -> tuple[Hashable, list[tuple[str, AgentConfig]]]:
        """Return the change token and :meth:`list_all` from one logical read.

        The GitHub registry builds a cache entry from a single call so the token
        it stores was computed from the very contents the index was built from:
        a write landing between two reads cannot pair one state's token with
        another state's registry. Backends that can serve both from one read
        override this; the default keeps the two-call contract for stores where
        the reads are already serialised.
        """
        return self.signature(), self.list_all()

    def shared_owner(self, name: str, *, user_id: str | None = None) -> str | None:
        """Return the owner of the agent ``name`` that a group share gives ``user_id``.

        ``None`` when nothing is shared under that name, and when ``user_id``
        owns an agent of that name: the own agent wins.
        """
        return None

    def get_shared(self, name: str, *, user_id: str | None = None) -> AgentDefinition | None:
        """Return the agent :meth:`shared_owner` resolves for ``user_id``.

        It comes from the row the membership and share query selected, so a
        concurrent unshare and edit can never surface a revision that was not shared.
        """
        return None

    def list_shared(self, *, user_id: str | None = None) -> Sequence[AgentDefinition]:
        """Return the agents :meth:`shared_owner` resolves for ``user_id``, sorted by name."""
        return []

    def get_shares(self, name: str, *, user_id: str | None = None) -> list[AgentShare]:
        """Return the groups the agent is shared with. Raises :class:`FileNotFoundError`."""
        raise AgentSharingUnsupportedError

    def set_shares(self, name: str, shares: Iterable[AgentShare], *, user_id: str | None = None) -> None:
        """Replace the groups the agent is shared with.

        Raises :class:`FileNotFoundError` for an unknown agent and
        :class:`AgentShareConflictError` when one of the groups already gets an
        agent of this name from another owner. A share whose owner is no longer
        an enabled admin has no effect and is replaced instead.
        """
        raise AgentSharingUnsupportedError
