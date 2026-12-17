"""Index owner-scoped top-level tasks in creation order."""

import sqlalchemy as sa
from alembic import op

revision = "0066_coord_task_list_index"
down_revision = "0065_batch_item_retry_generation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_coord_tasks_owner_created",
        "coord_tasks",
        ["owner_id", "created_at", "id"],
        if_not_exists=True,
        sqlite_where=sa.text("parent_id IS NULL"),
        postgresql_where=sa.text("parent_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_coord_tasks_owner_created", table_name="coord_tasks", if_exists=True)
