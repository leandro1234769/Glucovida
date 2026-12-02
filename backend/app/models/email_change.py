from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, LargeBinary, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class PendingEmailChange(Base):
    __tablename__ = "pending_email_changes"
    __table_args__ = (
        CheckConstraint("octet_length(token_hash) = 32", name="email_change_token_length"),
        CheckConstraint("expires_at > issued_at", name="email_change_expiry"),
        {"schema": "glucovida"},
    )

    user_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("glucovida.users.id", ondelete="CASCADE"), primary_key=True
    )
    email: Mapped[str] = mapped_column(String(254))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    auth_version: Mapped[int]
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
