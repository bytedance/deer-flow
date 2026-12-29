"""Helpers for attaching persisted channel connection ownership to inbound messages."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.channels.message_bus import InboundMessage
from deerflow.utils.time import coerce_iso


async def attach_connection_identity(
    inbound: InboundMessage,
    *,
    repo: Any,
    provider: str,
    workspace_id: str | None,
    fallback_without_workspace: bool = False,
) -> InboundMessage:
    """Attach connection metadata to an inbound message when a persisted binding exists."""
    if repo is None:
        return inbound

    workspace_candidates: list[str | None] = []
    if workspace_id:
        workspace_candidates.append(workspace_id)
    if fallback_without_workspace:
        workspace_candidates.append(None)
    if not workspace_candidates:
        return inbound

    for candidate in workspace_candidates:
        connection = await repo.find_connection_by_external_identity(
            provider=provider,
            external_account_id=inbound.user_id,
            workspace_id=candidate,
        )
        if connection is None:
            continue

        inbound.connection_id = connection["id"]
        inbound.owner_user_id = connection["owner_user_id"]
        inbound.workspace_id = connection.get("workspace_id")
        return inbound

    return inbound


def fallback_store_channel(channel_name: str, topic_id: str | None, repo: Any) -> str:
    """Select the binding namespace for a topic without a connection.

    Feishu deployments using connection identities keep unbound topics in a
    separate namespace. Room bindings and legacy deployments use the channel name.
    """
    if channel_name == "feishu" and topic_id and repo is not None:
        return "feishu-unbound"
    return channel_name


async def lookup_thread_id(msg: InboundMessage, *, repo: Any, store: Any) -> str | None:
    """Return the DeerFlow thread mapped to *msg*'s conversation/topic, if any.

    A message carrying a resolved connection is mapped in the connection repository
    and nowhere else (``ChannelManager._store_thread_id`` writes only there); every
    other message is mapped in the global ``ChannelStore`` (the shared
    ``channel_thread_bindings`` table, or the legacy JSON file on a memory database).
    Adapters that gate on "is this thread already ours?" must use this rather than
    reading the store directly, or bound users' threads look unengaged.
    """
    if msg.connection_id and repo is not None:
        return await repo.get_thread_id(msg.connection_id, msg.chat_id, msg.topic_id)
    if store is None:
        return None
    return await store.get_thread_id(fallback_store_channel(msg.channel_name, msg.topic_id, repo), msg.chat_id, topic_id=msg.topic_id)


def feishu_private_binding(connection: dict) -> dict[str, str] | None:
    """Return the exact live Feishu DM binding, including its revocation fence."""
    if connection.get("provider") != "feishu" or connection.get("status") != "connected":
        return None
    metadata = connection.get("metadata")
    if not isinstance(metadata, dict):
        return None
    chat_id = metadata.get("chat_id")
    if metadata.get("chat_type") != "p2p" or not chat_id or connection.get("workspace_id") != chat_id:
        return None
    return {
        "provider": "feishu",
        "id": connection["id"],
        "updated_at": connection["updated_at"],
        "chat_id": chat_id,
        "account_id": connection["external_account_id"],
    }


def is_dingtalk_private_binding(*, workspace_id: object, metadata: object, robot_code: str | None = None) -> bool:
    """Only a direct /connect authorizes a staff ID as a private destination."""
    if workspace_id not in (None, "") or not isinstance(metadata, Mapping) or metadata.get("conversation_type") != "1":
        return False
    bound_robot = metadata.get("robot_code")
    return isinstance(bound_robot, str) and bool(bound_robot.strip()) and (robot_code is None or robot_code == bound_robot)


def dingtalk_notice_binding(*, connection_id: str, updated_at: object, metadata: Mapping[str, Any]) -> dict[str, str]:
    """Identify the private binding that a DingTalk notice was queued for.

    ``updated_at`` works as a version, as it does in ``feishu_private_binding``:
    a disconnect, transfer or robot change moves it, so an old notice cannot
    match a later binding of the same staff ID.
    """
    return {"id": connection_id, "updated_at": coerce_iso(updated_at), "robot_code": metadata["robot_code"]}
