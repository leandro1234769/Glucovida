from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.security.access_tokens import AccessClaims
from app.models import AuthRefreshToken, AuthSession, User


SESSION_IDLE_TIMEOUT = timedelta(minutes=30)


class SessionExpired(Exception):
    """The persisted session no longer authorizes requests."""


async def touch_session(session: AsyncSession, claims: AccessClaims) -> None:
    now = func.statement_timestamp()
    async with session.begin():
        touched = await session.scalar(
            update(AuthSession).where(
                AuthSession.id == claims.session_id,
                AuthSession.user_id == claims.user_id,
                AuthSession.auth_version_at_creation == claims.auth_version,
                AuthSession.revoked_at.is_(None),
                AuthSession.absolute_expires_at > now,
                AuthSession.last_activity_at > now - SESSION_IDLE_TIMEOUT,
                User.id == AuthSession.user_id,
                User.account_status == "active",
                User.email_verified_at.is_not(None),
                User.auth_version == claims.auth_version,
            )
            .values(last_activity_at=func.greatest(AuthSession.last_activity_at, now))
            .returning(AuthSession.id)
        )
        if touched is None:
            raise SessionExpired


async def revoke_session(
    session: AsyncSession, target: AuthSession, revoked_at: datetime, *, reason: str,
) -> None:
    """Revoke a locked session and all of its unconsumed refresh tokens."""
    target.revoked_at = revoked_at
    target.revoke_reason = reason
    await session.execute(
        update(AuthRefreshToken)
        .where(
            AuthRefreshToken.session_id == target.id,
            AuthRefreshToken.consumed_at.is_(None),
            AuthRefreshToken.revoked_at.is_(None),
        )
        .values(
            revoked_at=func.greatest(AuthRefreshToken.issued_at, revoked_at),
            revoke_reason=reason,
        )
    )


async def lock_active_account(session: AsyncSession, claims: AccessClaims) -> User:
    user = await session.get(User, claims.user_id, with_for_update=True, populate_existing=True)
    active = await session.get(
        AuthSession, claims.session_id, with_for_update=True, populate_existing=True
    )
    now = await session.scalar(select(func.clock_timestamp()))
    if (
        user is None or user.account_status != "active" or user.email_verified_at is None
        or user.auth_version != claims.auth_version
        or active is None or active.user_id != user.id
        or active.auth_version_at_creation != claims.auth_version or active.revoked_at is not None
        or active.absolute_expires_at <= now or active.last_activity_at <= now - SESSION_IDLE_TIMEOUT
    ):
        raise SessionExpired
    return user
