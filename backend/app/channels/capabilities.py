"""Static capability checks shared by channel delivery and Gateway routes."""

from app.channels.catalog import get_channel_definition


def supports_proactive_notifications(provider: object) -> bool:
    definition = get_channel_definition(provider)
    return definition is not None and definition.proactive_notifications


def supports_proactive_group_notifications(provider: object) -> bool:
    definition = get_channel_definition(provider)
    return definition is not None and definition.proactive_group_notifications
