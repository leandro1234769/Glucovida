"""Store private glucose measurements and support creation audit events."""

import sqlalchemy as sa
from alembic import op

revision = "a42d19e8c406"
down_revision = "31a8dc295bf7"
branch_labels = None
depends_on = None

_SCHEMA = "glucovida"
_AUDIT_EVENTS = (
    "account_registered", "email_verification_completed", "login_succeeded",
    "login_failed", "login_locked", "session_created", "logout", "session_revoked",
    "sessions_revoked_all", "refresh_rotated", "refresh_reuse_detected",
    "password_changed", "password_recovery_requested", "password_recovery_completed",
    "account_suspended", "account_disabled",
)
_CREATED = "glucose_measurement_created"


def _audit_check(events: tuple[str, ...]) -> None:
    name = op.f("ck_audit_event_type")
    op.drop_constraint(name, "audit_events", schema=_SCHEMA, type_="check")
    literals = ", ".join(f"'{event}'" for event in events)
    op.create_check_constraint(name, "audit_events", f"event_type IN ({literals})", schema=_SCHEMA)


def upgrade() -> None:
    op.create_table(
        "glucose_measurements",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("value", sa.Numeric(), nullable=False),
        sa.Column("unit", sa.String(6), nullable=False),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("context", sa.String(16), nullable=True),
        sa.Column("notes", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_glucose_measurements")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["glucovida.users.id"], ondelete="CASCADE",
            name=op.f("fk_glucose_measurements_user_id_users"),
        ),
        sa.CheckConstraint(
            "(unit = 'mg/dL' AND value BETWEEN 20 AND 600) OR "
            "(unit = 'mmol/L' AND value BETWEEN 1.1 AND 33.3)",
            name=op.f("ck_glucose_unit_range"),
        ),
        sa.CheckConstraint("value = round(value, 2)", name=op.f("ck_glucose_precision")),
        sa.CheckConstraint(
            "context IN ('fasting', 'before_meal', 'after_meal', 'other')",
            name=op.f("ck_glucose_context"),
        ),
        sa.CheckConstraint(
            "measured_at <= created_at AND measured_at >= created_at - INTERVAL '8760 hours'",
            name=op.f("ck_glucose_recording_window"),
        ),
        schema=_SCHEMA,
    )
    op.create_index(
        "ix_glucose_measurements_user_measured_at", "glucose_measurements",
        ["user_id", "measured_at"], schema=_SCHEMA,
    )
    _audit_check((*_AUDIT_EVENTS, _CREATED))


def downgrade() -> None:
    # The preceding revision cannot represent CU04's audit event.
    op.execute("DELETE FROM glucovida.audit_events WHERE event_type = 'glucose_measurement_created'")
    _audit_check(_AUDIT_EVENTS)
    op.drop_table("glucose_measurements", schema=_SCHEMA)
