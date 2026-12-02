"""Store pending, version-bound email changes."""

import sqlalchemy as sa
from alembic import op

revision = "31a8dc295bf7"
down_revision = "e91cb80d6a42"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pending_email_changes",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("auth_version", sa.Integer(), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_pending_email_changes")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["glucovida.users.id"], ondelete="CASCADE",
            name=op.f("fk_pending_email_changes_user_id_users"),
        ),
        sa.UniqueConstraint("token_hash", name=op.f("uq_pending_email_changes_token_hash")),
        sa.CheckConstraint("octet_length(token_hash) = 32", name=op.f("ck_email_change_token_length")),
        sa.CheckConstraint("expires_at > issued_at", name=op.f("ck_email_change_expiry")),
        schema="glucovida",
    )


def downgrade() -> None:
    op.drop_table("pending_email_changes", schema="glucovida")
