"""Static capability checks shared by channel delivery and Gateway routes."""

from app.channels.catalog import get_channel_definition


def supports_private_reminder(provider: str, *, account: str, workspace: str, metadata: object) -> bool:
    """A requested reply to the original DM is separate from general proactive notices."""
    return (
        provider == "telegram"
        and isinstance(account, str)
        and account.isascii()
        and account.isdigit()
        and not account.startswith("0")
        and workspace == account
        and isinstance(metadata, dict)
        and metadata.get("chat_type") == "private"
        and metadata.get("chat_id") == workspace
    )


def supports_proactive_notifications(provider: object) -> bool:
    definition = get_channel_definition(provider)
    return definition is not None and definition.proactive_notifications


def supports_proactive_group_notifications(provider: object) -> bool:
    definition = get_channel_definition(provider)
    return definition is not None and definition.proactive_group_notifications
