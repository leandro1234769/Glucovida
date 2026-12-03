"""Add optimistic versioning and restricted measurement edit history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b64cf07a91e3"
down_revision = "a42d19e8c406"
branch_labels = None
depends_on = None

_SCHEMA = "glucovida"


def upgrade() -> None:
    op.add_column(
        "glucose_measurements", sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        schema=_SCHEMA,
    )
    op.create_check_constraint(op.f("ck_glucose_version"), "glucose_measurements", "version >= 1", schema=_SCHEMA)
    op.create_table(
        "glucose_measurement_edits",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("measurement_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("changes", JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_glucose_measurement_edits")),
        sa.ForeignKeyConstraint(
            ["measurement_id"], ["glucovida.glucose_measurements.id"], ondelete="CASCADE",
            name=op.f("fk_glucose_measurement_edits_measurement_id_glucose_measurements"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["glucovida.users.id"], ondelete="CASCADE",
            name=op.f("fk_glucose_measurement_edits_user_id_users"),
        ),
        schema=_SCHEMA,
    )
    op.create_index(
        "ix_glucose_measurement_edits_measurement_id", "glucose_measurement_edits",
        ["measurement_id"], schema=_SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("glucose_measurement_edits", schema=_SCHEMA)
    op.drop_constraint(op.f("ck_glucose_version"), "glucose_measurements", schema=_SCHEMA, type_="check")
    op.drop_column("glucose_measurements", "version", schema=_SCHEMA)
