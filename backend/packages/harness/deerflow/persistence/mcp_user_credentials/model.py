"""One encrypted credential per deployment server and authenticated user."""

from sqlalchemy import Double, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from deerflow.persistence.base import Base


class McpUserCredentialRow(Base):
    __tablename__ = "mcp_user_credentials"

    owner_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    server_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    credential_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # A new random revision also distinguishes revoke/recreate and A/B/A
    # transitions that another worker never observed in between.
    revision: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[float] = mapped_column(Double, nullable=False)
