from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class GlucoseMeasurement(Base):
    __tablename__ = "glucose_measurements"
    __table_args__ = (
        CheckConstraint(
            "(unit = 'mg/dL' AND value BETWEEN 20 AND 600) OR "
            "(unit = 'mmol/L' AND value BETWEEN 1.1 AND 33.3)",
            name="glucose_unit_range",
        ),
        CheckConstraint("value = round(value, 2)", name="glucose_precision"),
        CheckConstraint(
            "context IN ('fasting', 'before_meal', 'after_meal', 'other')",
            name="glucose_context",
        ),
        CheckConstraint(
            "measured_at <= created_at AND measured_at >= created_at - INTERVAL '8760 hours'",
            name="glucose_recording_window",
        ),
        CheckConstraint("version >= 1", name="glucose_version"),
        CheckConstraint(
            "(deleted_at IS NULL AND purge_after IS NULL) OR "
            "(deleted_at IS NOT NULL AND purge_after IS NOT NULL "
            "AND purge_after = deleted_at + INTERVAL '720 hours')",
            name="glucose_deletion_retention",
        ),
        Index("ix_glucose_measurements_purge_after", "purge_after", postgresql_where=text("purge_after IS NOT NULL")),
        Index("ix_glucose_measurements_user_measured_at", "user_id", "measured_at"),
        {"schema": "glucovida"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("glucovida.users.id", ondelete="CASCADE")
    )
    value: Mapped[Decimal] = mapped_column(Numeric())
    unit: Mapped[str] = mapped_column(String(6))
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    context: Mapped[str | None] = mapped_column(String(16))
    notes: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(server_default=text("1"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GlucoseMeasurementEdit(Base):
    __tablename__ = "glucose_measurement_edits"
    __table_args__ = (
        Index("ix_glucose_measurement_edits_measurement_id", "measurement_id"),
        {"schema": "glucovida"},
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    measurement_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("glucovida.glucose_measurements.id", ondelete="CASCADE")
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("glucovida.users.id", ondelete="CASCADE")
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    changes: Mapped[dict] = mapped_column(JSONB)
