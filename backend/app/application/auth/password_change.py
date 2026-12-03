import asyncio
from datetime import datetime
from uuid import UUID

import bcrypt
from pydantic import SecretStr
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.auth.session_activity import lock_active_account
from app.infrastructure.redis.registration_limits import RegistrationRateLimiter
from app.infrastructure.security.access_tokens import AccessClaims
from app.models import AuditEvent, AuthRefreshToken, AuthSession, PasswordRecoveryToken, PendingEmailChange, User
from app.schemas.auth import PasswordChangeInput


class InvalidCurrentPassword(Exception):
    """The supplied password cannot authorize the change."""


async def change_password(
    session: AsyncSession, claims: AccessClaims, data: PasswordChangeInput,
    limits: RegistrationRateLimiter,
) -> None:
    async with session.begin():
        user = await lock_active_account(session, claims)
        await limits.require_password_account(user.id)
        matches = await asyncio.to_thread(
            bcrypt.checkpw, data.current_password.get_secret_value().encode("utf-8"),
            user.password_hash.encode("ascii"),
        )
        if not matches:
            await limits.record_password_failure(user.id)
            raise InvalidCurrentPassword

        now = await replace_password(session, user, data.new_password, reason="password_change")
        session.add(AuditEvent(
            user_id=user.id, session_id=claims.session_id, occurred_at=now,
            event_type="password_changed", outcome="success",
        ))


async def replace_password(
    session: AsyncSession, user: User, password: SecretStr, *, reason: str,
) -> datetime:
    """Replace credentials and revoke outstanding grants for an already locked account."""
    new_hash = await asyncio.to_thread(
        bcrypt.hashpw, password.get_secret_value().encode("utf-8"),
        bcrypt.gensalt(rounds=12),
    )
    now = await session.scalar(select(func.clock_timestamp()))
    user.password_hash = new_hash.decode("ascii")
    user.password_changed_at = now
    user.updated_at = now
    user.auth_version += 1
    user.failed_login_attempts = 0
    user.login_locked_until = None

    await session.execute(
        update(AuthSession)
        .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=func.greatest(AuthSession.created_at, now), revoke_reason=reason)
    )
    await session.execute(
        update(AuthRefreshToken)
        .where(
            AuthRefreshToken.session_id.in_(select(AuthSession.id).where(AuthSession.user_id == user.id)),
            AuthRefreshToken.consumed_at.is_(None), AuthRefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=func.greatest(AuthRefreshToken.issued_at, now), revoke_reason=reason)
    )
    await session.execute(delete(PendingEmailChange).where(PendingEmailChange.user_id == user.id))
    await revoke_recovery_tokens(session, user.id, now)
    return now


async def revoke_recovery_tokens(session: AsyncSession, user_id: UUID, now: datetime) -> None:
    await session.execute(
        update(PasswordRecoveryToken)
        .where(
            PasswordRecoveryToken.user_id == user_id,
            PasswordRecoveryToken.consumed_at.is_(None),
            PasswordRecoveryToken.revoked_at.is_(None),
        )
        .values(revoked_at=func.greatest(PasswordRecoveryToken.issued_at, now))
    )
