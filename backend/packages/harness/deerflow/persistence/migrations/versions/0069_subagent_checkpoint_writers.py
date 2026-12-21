"""Register writers for ordinary subagent checkpoint history."""

import sqlalchemy as sa
from alembic import op

revision = "0069_subagent_checkpoint_writers"
down_revision = "0068_coordination_parent_thread"
branch_labels = None
depends_on = None

_TABLE = "subagent_checkpoint_writers"


def upgrade() -> None:
    # The SQLite guards require LangGraph's own tables, created after migrations.
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("thread_id", sa.String(64), nullable=False),
        sa.Column("checkpoint_ns", sa.Text(), nullable=False),
        sa.Column("thread_incarnation", sa.String(32), nullable=False),
        sa.Column("execution_id", sa.String(36), nullable=False),
        sa.Column("parent_run_id", sa.Text(), nullable=True),
        sa.Column("protocol_version", sa.Integer(), nullable=False),
        sa.Column("write_revision", sa.BigInteger(), nullable=False),
        sa.Column("closure_seq", sa.BigInteger(), nullable=True),
        sa.Column("closed_at_ms", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("(closure_seq IS NULL AND closed_at_ms IS NULL) OR (closure_seq IS NOT NULL AND closure_seq > 0 AND closed_at_ms IS NOT NULL AND write_revision > 0)", name="ck_subagent_writer_closure"),
        sa.CheckConstraint("protocol_version = 1", name="ck_subagent_writer_protocol"),
        sa.CheckConstraint("write_revision >= 0", name="ck_subagent_writer_revision"),
        sa.PrimaryKeyConstraint("thread_id", "checkpoint_ns"),
        sa.UniqueConstraint("thread_id", "execution_id", name="uq_subagent_writer_execution"),
        sa.UniqueConstraint("thread_id", "thread_incarnation", "closure_seq", name="uq_subagent_writer_closure"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return
    if bind.dialect.name == "sqlite":
        # Reserve the writer before checking emptiness, including under the
        # sqlite3 driver's legacy mode where a SELECT does not start a transaction.
        bind.exec_driver_sql("UPDATE subagent_checkpoint_writers SET write_revision = write_revision WHERE 0")
    elif bind.dialect.name == "postgresql":
        bind.exec_driver_sql("LOCK TABLE subagent_checkpoint_writers IN ACCESS EXCLUSIVE MODE")
    if bind.scalar(sa.text("SELECT 1 FROM subagent_checkpoint_writers LIMIT 1")):
        raise RuntimeError("Cannot downgrade a database with registered subagent checkpoint writers")

    if bind.dialect.name == "sqlite":
        # Both guards live on LangGraph's tables and would outlive this table.
        for table in ("checkpoints", "writes"):
            for action in ("insert", "update"):
                op.execute(f"DROP TRIGGER IF EXISTS df_dcr_v1_{table}_{action}")
    op.drop_table(_TABLE)
