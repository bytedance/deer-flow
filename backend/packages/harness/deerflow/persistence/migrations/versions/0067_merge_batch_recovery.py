"""Join batch recovery with explicit retry generations and task listing."""

from deerflow.persistence.migrations._batch_recovery import check_recovery_downgrade

revision = "0067_merge_batch_recovery"
down_revision = ("0066_coord_task_list_index", "0065_merge_batch_recovery")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    check_recovery_downgrade(revision)
