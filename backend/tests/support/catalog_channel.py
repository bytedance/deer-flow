"""In-memory text channel shared by the catalog router and browser tests."""

from fastapi import Body, FastAPI, HTTPException, Response

from app.channels.base import Channel
from app.channels.catalog import CHANNEL_DEFINITIONS, ChannelCredentialField, ChannelDefinition
from app.channels.service import get_channel_service

PROVIDER = "catalog-text"
DEFINITION = ChannelDefinition("Catalog Text", f"{__name__}:CatalogTextChannel", credential_fields=(ChannelCredentialField("token", "Token", secret=True),))


class CatalogTextChannel(Channel):
    def __init__(self, bus, config):
        super().__init__(PROVIDER, bus, config)

    async def start(self):
        self._running = True

    async def stop(self):
        self._running = False

    async def send(self, msg):
        pass

    async def receive(self, text: str, event_id: str):
        code = self._pending_connect_code(text)
        if code is not None:
            return await self._connection_repo.confirm_binding(provider=self.name, state=code, external_account_id="catalog-account", external_account_name="Catalog account", workspace_id="catalog-workspace", platform_event_id=event_id)
        return None


def mount_replay_channel(app: FastAPI) -> None:
    """Give the loopback replay Gateway a simulated platform ingress."""
    CHANNEL_DEFINITIONS[PROVIDER] = DEFINITION

    @app.post("/api/test-only/catalog-text/message", status_code=204, response_class=Response)
    async def deliver(text: str = Body(), event_id: str = Body()):
        service = get_channel_service()
        channel = service.get_channel(PROVIDER) if service else None
        if not isinstance(channel, CatalogTextChannel) or not channel.is_running:
            raise HTTPException(503, "Test channel is offline")
        if await channel.receive(text, event_id) is None:
            raise HTTPException(400, "Test channel could not confirm the binding")
        return Response(status_code=204)
