"""Add measurement tombstones and retention deadlines."""

import sqlalchemy as sa
from alembic import op

revision = "d7203fe1ac58"
down_revision = "b64cf07a91e3"
branch_labels = None
depends_on = None

_SCHEMA = "glucovida"
_EVENTS = (
    "account_registered", "email_verification_completed", "login_succeeded",
    "login_failed", "login_locked", "session_created", "logout", "session_revoked",
    "sessions_revoked_all", "refresh_rotated", "refresh_reuse_detected",
    "password_changed", "password_recovery_requested", "password_recovery_completed",
    "account_suspended", "account_disabled", "glucose_measurement_created",
)
_DELETE_EVENTS = ("glucose_measurement_deleted", "glucose_measurement_purged")


def _audit_check(events: tuple[str, ...]) -> None:
    name = op.f("ck_audit_event_type")
    op.drop_constraint(name, "audit_events", schema=_SCHEMA, type_="check")
    literals = ", ".join(f"'{event}'" for event in events)
    op.create_check_constraint(name, "audit_events", f"event_type IN ({literals})", schema=_SCHEMA)


def upgrade() -> None:
    for name in ("deleted_at", "purge_after"):
        op.add_column(
            "glucose_measurements", sa.Column(name, sa.DateTime(timezone=True), nullable=True),
            schema=_SCHEMA,
        )
    op.create_check_constraint(
        op.f("ck_glucose_deletion_retention"), "glucose_measurements",
        "(deleted_at IS NULL AND purge_after IS NULL) OR "
        "(deleted_at IS NOT NULL AND purge_after IS NOT NULL "
        "AND purge_after = deleted_at + INTERVAL '720 hours')",
        schema=_SCHEMA,
    )
    op.create_index(
        "ix_glucose_measurements_purge_after", "glucose_measurements", ["purge_after"],
        postgresql_where=sa.text("purge_after IS NOT NULL"), schema=_SCHEMA,
    )
    _audit_check((*_EVENTS, *_DELETE_EVENTS))


def downgrade() -> None:
    # Older code would expose logically deleted measurements if tombstones were dropped.
    op.execute("""
        DO $$
        BEGIN
            LOCK TABLE glucovida.glucose_measurements, glucovida.audit_events IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM glucovida.glucose_measurements WHERE deleted_at IS NOT NULL)
               OR EXISTS (SELECT 1 FROM glucovida.audit_events
                          WHERE event_type IN ('glucose_measurement_deleted', 'glucose_measurement_purged')) THEN
                RAISE EXCEPTION 'Cannot downgrade while CU07 deletion or purge history exists';
            END IF;
        END;
        $$
    """)
    _audit_check(_EVENTS)
    op.drop_index("ix_glucose_measurements_purge_after", table_name="glucose_measurements", schema=_SCHEMA)
    op.drop_constraint(op.f("ck_glucose_deletion_retention"), "glucose_measurements", schema=_SCHEMA, type_="check")
    for name in ("purge_after", "deleted_at"):
        op.drop_column("glucose_measurements", name, schema=_SCHEMA)
