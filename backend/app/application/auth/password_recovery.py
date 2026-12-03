from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe

from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.auth.password_change import replace_password, revoke_recovery_tokens
from app.models import AuditEvent, PasswordRecoveryToken, User


_RECOVERY_TTL = timedelta(minutes=30)


class InvalidRecoveryToken(Exception):
    """A recovery token is missing, expired, consumed or revoked."""


async def request_password_recovery(session: AsyncSession, email: str) -> SecretStr | None:
    async with session.begin():
        user = await session.scalar(
            select(User).where(User.email == email).with_for_update()
        )
        if user is None or user.account_status != "active" or user.email_verified_at is None:
            return None

        now = await session.scalar(select(func.clock_timestamp()))
        await revoke_recovery_tokens(session, user.id, now)
        token = token_urlsafe(32)
        session.add(PasswordRecoveryToken(
            user_id=user.id, token_hash=sha256(token.encode("ascii")).digest(),
            issued_at=now, expires_at=now + _RECOVERY_TTL,
        ))
        session.add(AuditEvent(
            user_id=user.id, occurred_at=now, event_type="password_recovery_requested",
            outcome="success",
        ))
        return SecretStr(token)


async def confirm_password_recovery(
    session: AsyncSession, token: str, password: SecretStr,
) -> None:
    token_hash = sha256(token.encode("ascii")).digest()
    async with session.begin():
        location = (await session.execute(
            select(PasswordRecoveryToken.id, PasswordRecoveryToken.user_id)
            .where(PasswordRecoveryToken.token_hash == token_hash)
        )).one_or_none()
        if location is None:
            raise InvalidRecoveryToken

        token_id, user_id = location
        user = await session.get(User, user_id, with_for_update=True, populate_existing=True)
        recovery = await session.get(PasswordRecoveryToken, token_id, populate_existing=True)
        now = await session.scalar(select(func.clock_timestamp()))
        if (
            user is None or user.account_status != "active" or user.email_verified_at is None
            or recovery is None or recovery.consumed_at is not None or recovery.revoked_at is not None
            or not recovery.issued_at <= now < min(recovery.expires_at, recovery.issued_at + _RECOVERY_TTL)
        ):
            raise InvalidRecoveryToken

        recovery.consumed_at = now
        changed_at = await replace_password(session, user, password, reason="password_recovery")
        session.add(AuditEvent(
            user_id=user.id, occurred_at=changed_at, event_type="password_recovery_completed",
            outcome="success",
        ))
