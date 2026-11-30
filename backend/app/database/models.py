from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    String,
    Text,
    Integer,
    DateTime,
    ForeignKey,
    JSON,
    UniqueConstraint,
    Index,
)
from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
)


def utc_now():
    return datetime.now(timezone.utc)


def generate_uuid():
    return str(uuid4())


class UTCDateTime(TypeDecorator):
    """Timezone-aware UTC datetimes on every backend.

    SQLite has no timezone support: DateTime(timezone=True) stores the
    value but returns it naive, so APIs would emit timestamps without an
    offset and browsers would read them as local time. This type
    normalizes to UTC on the way in and attaches UTC on the way out.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Naive datetimes are not allowed; use utc_now()")
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect):
        if value is None:
            return None
        # Stored values are UTC (naive on SQLite, aware elsewhere)
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class QueryJob(Base):
    __tablename__ = "query_jobs"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=generate_uuid
    )

    question: Mapped[str] = mapped_column(Text, nullable=False)

    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="QUEUED", index=True
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(100), nullable=False, unique=True
    )

    generated_sql: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utc_now, nullable=False
    )

    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    steps: Mapped[list["QueryJobStep"]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="QueryJobStep.step_order",
    )

    events: Mapped[list["QueryJobEvent"]] = relationship(
        back_populates="job",
        cascade="all, delete-orphan",
    )


class QueryJobStep(Base):
    __tablename__ = "query_job_steps"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=generate_uuid
    )

    job_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("query_jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    step_name: Mapped[str] = mapped_column(String(100), nullable=False)

    step_order: Mapped[int] = mapped_column(Integer, nullable=False)

    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PENDING"
    )

    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    error_message: Mapped[str | None] = mapped_column(Text)

    job: Mapped["QueryJob"] = relationship(back_populates="steps")

    __table_args__ = (
        UniqueConstraint("job_id", "step_name", name="uq_job_step"),
    )


class QueryJobEvent(Base):
    __tablename__ = "query_job_events"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True
    )

    job_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("query_jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    event_type: Mapped[str] = mapped_column(String(50), nullable=False)

    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utc_now, nullable=False
    )

    job: Mapped["QueryJob"] = relationship(back_populates="events")


Index(
    "ix_job_events_job_id_event_id",
    QueryJobEvent.job_id,
    QueryJobEvent.id,
)
