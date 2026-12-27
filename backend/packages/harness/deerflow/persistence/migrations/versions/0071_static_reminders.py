"""Pin one-time reminders to their originating private channel binding."""

import sqlalchemy as sa
from alembic import op

from deerflow.persistence.migrations._helpers import safe_add_column, safe_drop_column

revision = "0071_static_reminders"
down_revision = "0070_group_shared_agents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    safe_add_column("scheduled_tasks", sa.Column("reminder_binding_id", sa.String(64), nullable=True))


def check_downgrade() -> None:
    # Losing the discriminator would let an older scheduler run literal text as instructions.
    bind = op.get_bind()
    if "reminder_binding_id" in {column["name"] for column in sa.inspect(bind).get_columns("scheduled_tasks")}:
        if bind.execute(sa.text("SELECT 1 FROM scheduled_tasks WHERE reminder_binding_id IS NOT NULL LIMIT 1")).first():
            raise RuntimeError("Delete static reminders before downgrading the scheduler")


def downgrade() -> None:
    check_downgrade()
    safe_drop_column("scheduled_tasks", "reminder_binding_id")
