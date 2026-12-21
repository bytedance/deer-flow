"""Per-namespace ownership and closure evidence for ordinary subagent history."""

from sqlalchemy import BigInteger, CheckConstraint, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from deerflow.persistence.base import Base


class SubagentCheckpointWriterRow(Base):
    """A registration is not proof of closure until its sequence is assigned."""

    __tablename__ = "subagent_checkpoint_writers"

    # LangGraph's physical address stays unique across thread incarnations.
    thread_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    checkpoint_ns: Mapped[str] = mapped_column(Text, primary_key=True)
    thread_incarnation: Mapped[str] = mapped_column(String(32))
    execution_id: Mapped[str] = mapped_column(String(36))
    parent_run_id: Mapped[str | None] = mapped_column(Text)
    protocol_version: Mapped[int] = mapped_column(Integer)
    write_revision: Mapped[int] = mapped_column(BigInteger)
    closure_seq: Mapped[int | None] = mapped_column(BigInteger)
    closed_at_ms: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        UniqueConstraint("thread_id", "execution_id", name="uq_subagent_writer_execution"),
        UniqueConstraint("thread_id", "thread_incarnation", "closure_seq", name="uq_subagent_writer_closure"),
        CheckConstraint("protocol_version = 1", name="ck_subagent_writer_protocol"),
        CheckConstraint("write_revision >= 0", name="ck_subagent_writer_revision"),
        CheckConstraint(
            "(closure_seq IS NULL AND closed_at_ms IS NULL) OR (closure_seq IS NOT NULL AND closure_seq > 0 AND closed_at_ms IS NOT NULL AND write_revision > 0)",
            name="ck_subagent_writer_closure",
        ),
    )
