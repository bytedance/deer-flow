"""Store OIDC group memberships and the groups an agent is shared with."""

import sqlalchemy as sa
from alembic import op

revision = "0069_group_shared_agents"
down_revision = "0068_coordination_parent_thread"
branch_labels = None
depends_on = None

_GROUPS = "user_groups"
_SHARES = "agent_shares"


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_GROUPS):
        op.create_table(
            _GROUPS,
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("provider", sa.String(32), primary_key=True),
            sa.Column("group_name", sa.String(255), primary_key=True),
        )
    if not sa.inspect(op.get_bind()).has_table(_SHARES):
        op.create_table(
            _SHARES,
            sa.Column("agent_id", sa.String(64), sa.ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("provider", sa.String(32), primary_key=True),
            sa.Column("group_name", sa.String(255), primary_key=True),
            sa.Column("agent_name", sa.String(128), nullable=False),
            sa.UniqueConstraint("provider", "group_name", "agent_name", name="uq_agent_shares_group_agent"),
        )


def downgrade() -> None:
    for table in (_SHARES, _GROUPS):
        if sa.inspect(op.get_bind()).has_table(table):
            op.drop_table(table)
