import asyncio
from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe

import bcrypt
from pydantic import SecretStr
from psycopg.errors import UniqueViolation
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.auth.password_change import InvalidCurrentPassword, revoke_recovery_tokens
from app.application.auth.session_activity import lock_active_account
from app.infrastructure.security.access_tokens import AccessClaims
from app.models import PendingEmailChange, User


class EmailUnavailable(Exception):
    """The requested address cannot replace the primary email."""


class InvalidEmailChange(Exception):
    """The verification token cannot be used."""


async def request_email_change(
    session: AsyncSession, claims: AccessClaims, email: str, password: SecretStr, *,
    verification_ttl: timedelta,
) -> SecretStr:
    async with session.begin():
        user = await lock_active_account(session, claims)
        matches = await asyncio.to_thread(
            bcrypt.checkpw, password.get_secret_value().encode("utf-8"),
            user.password_hash.encode("ascii"),
        )
        if not matches:
            raise InvalidCurrentPassword

        occupied = await session.scalar(select(User.id).where(User.email == email))
        if occupied is not None:
            raise EmailUnavailable

        pending = await session.get(PendingEmailChange, user.id, populate_existing=True)
        if pending is None:
            pending = PendingEmailChange(user_id=user.id)
            session.add(pending)

        now = await session.scalar(select(func.clock_timestamp()))
        token = token_urlsafe(32)
        pending.email = email
        pending.token_hash = sha256(token.encode("ascii")).digest()
        pending.auth_version = user.auth_version
        pending.issued_at = now
        pending.expires_at = now + verification_ttl
        return SecretStr(token)


async def confirm_email_change(session: AsyncSession, claims: AccessClaims, token: str) -> None:
    try:
        async with session.begin():
            user = await lock_active_account(session, claims)
            pending = await session.get(PendingEmailChange, user.id, populate_existing=True)
            now = await session.scalar(select(func.clock_timestamp()))
            if (
                pending is None or pending.auth_version != user.auth_version
                or not pending.issued_at <= now < pending.expires_at
                or not compare_digest(pending.token_hash, sha256(token.encode("ascii")).digest())
            ):
                raise InvalidEmailChange

            user.email = pending.email
            user.email_verified_at = now
            user.updated_at = now
            await session.delete(pending)
            await revoke_recovery_tokens(session, user.id, now)
    except IntegrityError as error:
        original = error.orig
        if isinstance(original, UniqueViolation) and original.diag.constraint_name == "uq_users_email":
            raise EmailUnavailable from None
        raise
