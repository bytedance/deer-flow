"""add MCP user credential storage

Revision ID: 0069_mcp_user_credentials
Revises: 0068_coordination_parent_thread
Create Date: 2026-12-13 16:03:07.925210

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0069_mcp_user_credentials"
down_revision: str | Sequence[str] | None = "0068_coordination_parent_thread"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "mcp_user_credentials",
        sa.Column("owner_user_id", sa.String(length=64), nullable=False),
        sa.Column("server_key", sa.String(length=255), nullable=False),
        sa.Column("credential_enc", sa.Text(), nullable=True),
        sa.Column("revision", sa.String(length=32), nullable=False),
        sa.Column("updated_at", sa.Double(), nullable=False),
        sa.PrimaryKeyConstraint("owner_user_id", "server_key"),
        if_not_exists=True,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("mcp_user_credentials", if_exists=True)
