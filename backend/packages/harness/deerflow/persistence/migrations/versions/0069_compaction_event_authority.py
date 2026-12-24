"""Allow fenced manual compaction marker events."""

from alembic import op

from deerflow.persistence.run.producer import install_event_guard

revision = "0069_compaction_event_authority"
down_revision = "0068_coordination_parent_thread"
branch_labels = None
depends_on = None


def upgrade() -> None:
    install_event_guard(op.get_bind())


def downgrade() -> None:
    # The producer guard is cumulative and must remain compatible with rows
    # written while this revision was active.
    install_event_guard(op.get_bind())
